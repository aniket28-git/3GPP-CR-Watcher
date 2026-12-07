"""Phase 12.4: the exact text a CR changes, read from the tracked changes in its Word file.

3GPP CRs are written as the spec text with Word "track changes" on: inserted text is
inside <w:ins> elements, deleted text inside <w:del> (with <w:delText> instead of
<w:t>), moved text inside <w:moveTo>/<w:moveFrom>. This module walks the document body
after the cover sheet, keeps every paragraph that has an insertion or deletion, and
remembers the clause heading above it, so the CR page can show the change like a code
diff, grouped by clause:

    5.3.5.3  Reception of an RRCReconfiguration by the UE
      ... the UE shall [-start-] {+restart+} timer T304 ...

Nothing here is AI: it is the author's own markup, word for word. A CR written without
track changes (some are) is stored as "no tracked changes" and the page says so.

Python idiom: lxml elements work like a tree of nodes; `el.tag` is the element name with
its namespace in braces, `el.iter(name)` walks all descendants with that name.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import asdict, dataclass, field

from cr_watcher.enrich import W, _cover_table

OK = "ok"
NONE_FOUND = "no tracked changes"

MAX_PARAGRAPHS = 150          # a huge CR (e.g. a new feature) is cut here; the page says how many more
CONTEXT_CHARS = 160           # unchanged text kept on each side of a change inside one paragraph
HEADING_STYLE = re.compile(r"^(heading|berschrift|h)\s*([1-9])$", re.I)
SEPARATOR = re.compile(r"^[\s*]*(next|first|end of|start of|\d+(st|nd|rd|th))\b.*change", re.I)  # "* * * Next change * * *"

INS_TAGS = (W + "ins", W + "moveTo")
DEL_TAGS = (W + "del", W + "moveFrom")
WRAPPERS = (W + "hyperlink", W + "smartTag", W + "fldSimple", W + "sdt", W + "sdtContent",
            W + "customXml", W + "bdo", W + "dir")
FIGURE_TAGS = (W + "drawing", W + "pict", W + "object")


@dataclass
class ChangedParagraph:
    clause: str                                   # nearest heading above, "" before the first one
    segments: list[list[str]] = field(default_factory=list)   # [["same"|"ins"|"del", text], ...]
    in_table: bool = False


@dataclass
class Changes:
    status: str = OK
    paragraphs: list[ChangedParagraph] = field(default_factory=list)
    more: int = 0                                 # changed paragraphs left out after MAX_PARAGRAPHS
    inserted_words: int = 0
    deleted_words: int = 0

    def to_json(self) -> str:
        return json.dumps({"paragraphs": [asdict(p) for p in self.paragraphs], "more": self.more})


# ---- walking one paragraph ----------------------------------------------------------------

def _run_text(r) -> str:
    """Text of one <w:r>: normal and deleted text, tabs and breaks as spaces, figures as [figure]."""
    out = []
    for el in r.iter():
        if el.tag in (W + "t", W + "delText"):
            out.append(el.text or "")
        elif el.tag in (W + "tab", W + "br", W + "cr"):
            out.append(" ")
        elif el.tag in FIGURE_TAGS:
            out.append(" [figure] ")
        elif el.tag == W + "sym":
            out.append("•")
    return "".join(out)


def _segments(p) -> list[list[str]]:
    """[[kind, text], ...] for one paragraph, in reading order, adjacent equal kinds merged."""
    segs: list[list[str]] = []

    def add(kind: str, text: str) -> None:
        if not text:
            return
        if segs and segs[-1][0] == kind:
            segs[-1][1] += text
        else:
            segs.append([kind, text])

    def walk(node, kind: str) -> None:
        for child in node:
            tag = child.tag
            if tag == W + "r":
                add(kind, _run_text(child))
            elif tag in INS_TAGS:
                walk(child, "ins")
            elif tag in DEL_TAGS:
                walk(child, "del")
            elif tag in WRAPPERS:
                walk(child, kind)
            # w:pPr (paragraph properties, incl. an inserted paragraph mark), bookmarks,
            # comments and proofing marks carry no text: skipped.

    walk(p, "same")
    return segs


def _trim(segs: list[list[str]]) -> list[list[str]]:
    """Shorten long unchanged stretches to CONTEXT_CHARS on each side of a change; tidy spaces."""
    out = []
    for i, (kind, text) in enumerate(segs):
        text = re.sub(r"\s+", " ", text)
        if kind == "same":
            first, last = i == 0, i == len(segs) - 1
            limit = CONTEXT_CHARS if (first or last) else 2 * CONTEXT_CHARS
            if len(text) > limit:
                if first:
                    text = "… " + text[-CONTEXT_CHARS:].lstrip()
                elif last:
                    text = text[:CONTEXT_CHARS].rstrip() + " …"
                else:
                    text = text[:CONTEXT_CHARS].rstrip() + " … " + text[-CONTEXT_CHARS:].lstrip()
        out.append([kind, text])
    while out and not out[0][1].strip():
        out.pop(0)
    while out and not out[-1][1].strip():
        out.pop()
    return out


def _style(p) -> str:
    ps = p.find(W + "pPr")
    st = ps.find(W + "pStyle") if ps is not None else None
    return (st.get(W + "val") or "") if st is not None else ""


def _style_names(z: zipfile.ZipFile) -> dict[str, str]:
    """{style id: style name} from word/styles.xml.

    Needed because a Word set to another language stores ids such as "4" or
    "berschrift4" in the document; only the name ("heading 3") says it is a heading.
    """
    from lxml import etree
    try:
        root = etree.fromstring(z.read("word/styles.xml"))
    except KeyError:
        return {}
    names = {}
    for st in root.iter(W + "style"):
        name = st.find(W + "name")
        if name is not None:
            names[st.get(W + "styleId") or ""] = name.get(W + "val") or ""
    return names


def _is_heading(p, names: dict[str, str]) -> bool:
    sid = _style(p)
    for candidate in (sid, names.get(sid, "")):
        if HEADING_STYLE.match(candidate.replace(" ", "")):
            return True
    return False


# ---- the whole document -------------------------------------------------------------------

def extract_changes(docx_bytes: bytes) -> Changes:
    """Every changed paragraph after the cover sheet, with its clause. Raises ValueError for a bad file."""
    try:
        with zipfile.ZipFile(io.BytesIO(docx_bytes)) as z:
            xml = z.read("word/document.xml")
            names = _style_names(z)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError(f"cannot open the Word file: {exc}") from exc
    from lxml import etree                         # python-docx depends on lxml, so it is installed
    body = etree.fromstring(xml).find(W + "body")
    if body is None:
        raise ValueError("the Word file has no body")

    # Skip the cover sheet: its table and everything before it (header table, title).
    cover = _cover_table(body)
    skip = set(cover.iter(W + "p")) if cover is not None else set()
    started = cover is None

    out = Changes()
    clause = ""
    for el in body.iter(W + "p", W + "tbl"):
        if el.tag == W + "tbl":
            if el is cover:
                started = True                     # paragraphs after the cover table are the spec text
            continue
        if not started or el in skip:
            continue
        segs = _segments(el)
        plain = "".join(t for k, t in segs if k != "del").strip()
        heading_itself = _is_heading(el, names)
        if heading_itself and plain:
            clause = re.sub(r"\s+", " ", plain)
        if SEPARATOR.match(plain or ""):
            continue
        if not any(k in ("ins", "del") and t.strip() for k, t in segs):
            continue
        out.inserted_words += sum(len(t.split()) for k, t in segs if k == "ins")
        out.deleted_words += sum(len(t.split()) for k, t in segs if k == "del")
        if len(out.paragraphs) >= MAX_PARAGRAPHS:
            out.more += 1
            continue
        in_table = any(a.tag == W + "tc" for a in el.iterancestors())
        out.paragraphs.append(ChangedParagraph(clause="" if heading_itself else clause,
                                               segments=_trim(segs), in_table=in_table))
    if not out.paragraphs:
        out.status = NONE_FOUND
    return out


def changes_view(row) -> dict | None:
    """A cr_changes row for the CR page: clauses with their changed paragraphs, in order."""
    if row is None:
        return None
    data = json.loads(row["json"]) if row["json"] else {"paragraphs": [], "more": 0}
    groups: list[dict] = []
    for p in data["paragraphs"]:
        if not groups or groups[-1]["clause"] != p["clause"]:
            groups.append({"clause": p["clause"], "paragraphs": []})
        groups[-1]["paragraphs"].append(p)
    return {"status": row["status"], "error": row["error"], "groups": groups, "more": data.get("more", 0),
            "n": len(data["paragraphs"]), "ins": row["inserted_words"], "del": row["deleted_words"],
            "wg_doc": row["wg_doc"], "created_at": row["created_at"]}


# ---- Phase 12.8: search inside the changed text -------------------------------------------------

PARTS = {"changed": "inserted or deleted text", "ins": "inserted text", "del": "deleted text",
         "any": "anywhere in a changed paragraph"}


def _pieces(text: str, needle: str) -> list[list]:
    """'... T304 ...' -> [["... ", False], ["T304", True], [" ...", False]] (case-insensitive)."""
    out, low, n, i = [], text.lower(), needle.lower(), 0
    while True:
        j = low.find(n, i)
        if j < 0:
            if i < len(text):
                out.append([text[i:], False])
            return out
        if j > i:
            out.append([text[i:j], False])
        out.append([text[j:j + len(n)], True])
        i = j + len(n)


def search_changes(con, needle: str, part: str = "changed") -> dict:
    """{(spec, cr_no, rev): {"hits": n, "clause": ..., "segments": [[kind, pieces], ...]}} for every
    stored CR revision whose tracked changes contain `needle` (case-insensitive).

    part: "changed" (inserted or deleted text, the default), "ins", "del", or "any" (also the
    unchanged words around a change). The first matching paragraph is returned for the snippet.
    Done in Python rather than SQL because the text sits inside JSON (a few thousand rows at most).
    """
    needle = (needle or "").strip()
    if not needle:
        return {}
    kinds = {"changed": ("ins", "del"), "ins": ("ins",), "del": ("del",)}.get(part, ("ins", "del", "same"))
    n = needle.lower()
    found: dict = {}
    for r in con.execute("SELECT spec, cr_no, rev, json FROM cr_changes WHERE status='ok'"):
        hits, first = 0, None
        for p in json.loads(r["json"] or "{}").get("paragraphs", []):
            k = sum(t.lower().count(n) for kind, t in p["segments"] if kind in kinds)
            if k:
                hits += k
                if first is None:
                    first = {"clause": p["clause"],
                             "segments": [[kind, _pieces(t, needle) if kind in kinds else [[t, False]]]
                                          for kind, t in p["segments"]]}
        if hits:
            found[(r["spec"], r["cr_no"], r["rev"])] = {"hits": hits, **first}
    return found
