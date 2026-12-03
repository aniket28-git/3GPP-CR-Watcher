"""Phase 12: who proposed a CR, who supported it or raised concerns and why, what changed
between revisions, and the outcome - every statement tied to the exact source passage.

Sources (spike, 4 Dec 2026):
  * proposing companies          portal CR list (cr.wg_source)              exact, already stored
  * revision chain and outcome   stored revisions + the WG TDoc list .xlsx  exact
                                 ("Is revision of", "Revised to", "TDoc Status", "Secretary Remarks")
  * who said what                chair notes (RAN: <meeting>/Inbox/Chairs_Notes/*.docx) and the
                                 meeting report (<meeting>/Report/, newest version of each file)
                                 - 84 % of RAN2#136 and 100 % of CT1#164 CR TDocs were mentioned
  * email-discussion summaries   rarely about maintenance CRs (1 of 20 at RAN2#136); used only
                                 when one of the meeting's documents mentions the CR's TDoc

Pipeline per CR (newest revision):
  MeetingSource.documents()  meeting folder via the portal redirect of one of its TDocs, FTP
                             listing, download + cache (data/cache/meetings/<meeting>/)
  find_passages()            paragraphs that mention ANY of the CR's TDoc numbers (all
                             revisions), plus the few paragraphs after (decision, comments),
                             each with an id P1, P2 ... and its source file + URL
  summarize_discussion()     the LLM sees ONLY those passages; every claim must name a
                             passage id; claims with an unknown id are dropped; no passages
                             -> "no recorded discussion" without asking the LLM
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import time
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote

import requests

log = logging.getLogger(__name__)

PROMPT_VERSION = "p12.1"
TDOC = re.compile(r"\b(?:R[1-5P]|C[1-6P]|S[1-6P])-\d{6,7}\b")   # R2-2608332, C1-266077, RP-253744
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
ROW_LINK = re.compile(r'<a\s+(class="file"\s+)?href="(https?://[^"]+)"')   # 3GPP FTP web listing
CHAIR_DIR = re.compile(r"chair", re.I)
VERSION = re.compile(r"[_ -]v(\d+)(?=\.\w+$)", re.I)
MAX_PASSAGES, MAX_PASSAGE_CHARS, AFTER = 12, 1500, 4

NO_DISCUSSION = "no recorded discussion"
STATUSES = ("ok", NO_DISCUSSION, "passages only", "AI unavailable")


def meeting_slug(meeting: str) -> str:
    """'RAN2#136' -> 'RAN2_136' (folder names)."""
    return re.sub(r"[^A-Za-z0-9]+", "_", meeting).strip("_")


# ---- reading documents ------------------------------------------------------------------------

def _para_text(p) -> str:
    parts = []
    for el in p.iter(W + "t", W + "tab", W + "br"):
        parts.append(el.text or "" if el.tag == W + "t" else " | ")
    text = " ".join("".join(parts).split())
    text = re.sub(r"(\s*\|\s*)+", " | ", text)          # empty table cells / tab runs -> one " | "
    return text.strip(" |")


def docx_paragraphs(data: bytes) -> list[str]:
    """Every non-empty paragraph, in document order (table cells included), tabs as ' | '."""
    import docx  # python-docx
    body = docx.Document(io.BytesIO(data)).element.body
    return [t for t in (_para_text(p) for p in body.iter(W + "p")) if t]


def read_document(name: str, data: bytes) -> list[tuple[str, list[str]]]:
    """[(inner name, paragraphs)] for a .docx or a .zip holding .docx files. Others are skipped."""
    out = []
    try:
        if name.lower().endswith(".docx"):
            out.append((name, docx_paragraphs(data)))
        elif name.lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for m in z.namelist():
                    if m.lower().endswith(".docx") and not m.split("/")[-1].startswith("~$"):
                        out.append((f"{name}/{m}", docx_paragraphs(z.read(m))))
    except Exception as exc:  # noqa: BLE001 - one bad document must not stop the others
        log.warning("cannot read %s: %s", name, exc)
    return out


def read_tdoc_list(data: bytes) -> dict[str, dict]:
    """TDoc list .xlsx -> {tdoc: row dict}. Stops at the first empty row (the sheet claims 1M rows)."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    rows = wb.active.iter_rows(values_only=True)
    header = [str(h or "") for h in next(rows)]
    out = {}
    for r in rows:
        if not r or not r[0]:
            break
        d = {h: ("" if v is None else str(v)) for h, v in zip(header, r)}
        out[d.get("TDoc", "")] = d
    wb.close()
    return out


# ---- fetching a meeting's documents ----------------------------------------------------------------

@dataclass
class Doc:
    name: str          # file name (inner file for a zip: "Report_v05.zip/Report_v05.docx")
    url: str           # where a reader can open it (3GPP FTP), "" offline
    paragraphs: list[str]


@dataclass
class Meeting:
    meeting: str
    docs: list[Doc] = field(default_factory=list)
    tdoc_list: dict = field(default_factory=dict)
    error: str = ""


class MeetingSource:
    """Finds, downloads and caches a WG meeting's chair notes, report and TDoc list.

    offline_dir: read tests/fixtures/discussions/<RAN2_136>/ instead of the network.
    """

    def __init__(self, cfg, session: Optional[requests.Session] = None, offline_dir: Optional[Path] = None,
                 relist_days: float = 3):
        self.cfg, self.offline_dir, self.relist_days = cfg, offline_dir, relist_days
        self._session = session
        self._last = 0.0
        self._memo: dict[str, Meeting] = {}

    @property
    def session(self):
        if self._session is None:
            from cr_watcher.fetch import make_session
            self._session = make_session(self.cfg)
        return self._session

    def _get(self, url: str) -> requests.Response:
        wait = self.cfg.request_delay_s - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        r = self.session.get(url, timeout=self.cfg.timeout_s)
        self._last = time.time()
        r.raise_for_status()
        return r

    def _listing(self, url: str) -> list[tuple[str, bool]]:
        body = self._get(url).text.split("<tbody>", 1)[-1].split("</tbody>", 1)[0]
        base = url.rstrip("/")
        return [(h, not cls) for cls, h in ROW_LINK.findall(body)
                if h.rstrip("/").startswith(base) and h.rstrip("/") != base]

    def folder(self, store, meeting: str, tdoc: str) -> str:
        """The meeting's FTP folder, from the portal redirect of one of its TDocs (cached in cr_meeting)."""
        row = store.db.execute("SELECT folder FROM cr_meeting WHERE meeting=?", (meeting,)).fetchone()
        if row and row["folder"]:
            return row["folder"]
        from cr_watcher.enrich import JS_REDIRECT, TDOC_DOWNLOAD
        m = JS_REDIRECT.search(self._get(TDOC_DOWNLOAD.format(tdoc)).text)
        if not m or "/Docs/" not in m.group(1):
            raise RuntimeError(f"no meeting folder found via {tdoc}")
        folder = m.group(1).rsplit("/Docs/", 1)[0] + "/"
        store.db.execute("INSERT OR REPLACE INTO cr_meeting (meeting, folder, listed_at, files) VALUES (?, ?, NULL, NULL)",
                         (meeting, folder))
        store.db.commit()
        return folder

    def _pick(self, folder: str) -> list[str]:
        """URLs to fetch: chair notes, newest version of each report file, newest TDoc list."""
        top = self._listing(folder)
        picks: list[str] = []
        for url, is_dir in top:
            name = unquote(url.rstrip("/").rsplit("/", 1)[-1]).lower()
            if not is_dir:
                continue
            if name == "inbox":
                for u, d in self._listing(url):
                    if d and CHAIR_DIR.search(unquote(u)):
                        picks += [f for f, fd in self._listing(u) if not fd and f.lower().endswith((".docx", ".zip"))]
            elif name == "report":
                files = [f for f, fd in self._listing(url) if not fd and f.lower().endswith((".docx", ".zip"))]
                newest: dict[str, tuple[int, str]] = {}
                for f in files:
                    m = VERSION.search(f)
                    family = VERSION.sub("", f) if m else f
                    v = int(m.group(1)) if m else -1
                    if family not in newest or v > newest[family][0]:
                        newest[family] = (v, f)
                picks += [f for _, f in newest.values()]
            elif name in ("tdoclist", "tdoc_list"):
                xl = sorted(f for f, fd in self._listing(url) if not fd and f.lower().endswith(".xlsx"))
                picks += xl[-1:]
        return picks

    def meeting(self, store, meeting: str, tdoc: str) -> Meeting:
        if meeting in self._memo:
            return self._memo[meeting]
        res = Meeting(meeting)
        slug = meeting_slug(meeting)
        try:
            if self.offline_dir is not None:
                d = self.offline_dir / slug
                files = [(p.name, "", p.read_bytes()) for p in sorted(d.glob("*"))] if d.exists() else []
            else:
                files = self._download(store, meeting, tdoc, self.cfg.cache_dir / "meetings" / slug)
            for name, url, data in files:
                if name.lower().endswith(".xlsx"):
                    res.tdoc_list.update(read_tdoc_list(data))
                else:
                    res.docs += [Doc(n, url, ps) for n, ps in read_document(name, data)]
        except Exception as exc:  # noqa: BLE001 - one meeting must not stop the run
            res.error = f"{type(exc).__name__}: {exc}"
            log.warning("meeting %s: %s", meeting, res.error)
        self._memo[meeting] = res
        return res

    def _download(self, store, meeting: str, tdoc: str, cache: Path) -> list[tuple[str, str, bytes]]:
        row = store.db.execute("SELECT * FROM cr_meeting WHERE meeting=?", (meeting,)).fetchone()
        fresh = row and row["listed_at"] and (datetime.now(timezone.utc) - datetime.fromisoformat(row["listed_at"])
                                              < timedelta(days=self.relist_days))
        if fresh:
            urls = json.loads(row["files"] or "[]")
        else:
            folder = self.folder(store, meeting, tdoc)
            urls = self._pick(folder)
            store.db.execute("UPDATE cr_meeting SET listed_at=?, files=? WHERE meeting=?",
                             (datetime.now(timezone.utc).isoformat(timespec="seconds"), json.dumps(urls), meeting))
            store.db.commit()
        out = []
        cache.mkdir(parents=True, exist_ok=True)
        for u in urls:
            name = unquote(u.rsplit("/", 1)[-1])
            path = cache / re.sub(r'[<>:"/\\|?*#]+', "_", name)
            if not path.exists():
                path.write_bytes(self._get(u).content)
            out.append((name, u, path.read_bytes()))
        return out


# ---- passages ------------------------------------------------------------------------------------

@dataclass
class Passage:
    id: str
    source: str        # document name
    url: str
    index: int         # first paragraph number in the document
    text: str


def find_passages(tdocs: set[str], docs: list[Doc]) -> list[Passage]:
    """Paragraphs mentioning any TDoc in `tdocs`, plus up to AFTER following paragraphs
    (stopping where another contribution starts). Overlaps merged, duplicates dropped."""
    out: list[Passage] = []
    seen: set[str] = set()
    for d in docs:
        ps = d.paragraphs
        spans: list[list[int]] = []
        for i, p in enumerate(ps):
            if tdocs & set(TDOC.findall(p)):
                end = i
                for j in range(i + 1, min(i + 1 + AFTER, len(ps))):
                    m = TDOC.match(ps[j])
                    if m and m.group(0) not in tdocs:      # next contribution begins
                        break
                    end = j
                if spans and i <= spans[-1][1] + 1:
                    spans[-1][1] = max(spans[-1][1], end)
                else:
                    spans.append([i, end])
        for a, b in spans:
            text = "\n".join(ps[a:b + 1])[:MAX_PASSAGE_CHARS]
            key = re.sub(r"\W+", "", text.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append(Passage("", d.name, d.url, a, text))
    # chair notes / session notes first (richer), then reports; keep the first MAX_PASSAGES
    out.sort(key=lambda p: (0 if re.search(r"chair|session|notes", p.source, re.I) else 1))
    out = out[:MAX_PASSAGES]
    for n, p in enumerate(out, start=1):
        p.id = f"P{n}"
    return out


def revision_chain(revs: list[dict], tdoc_list: dict) -> list[dict]:
    """Exact revision history: stored revisions + TDoc list facts (no AI)."""
    chain = []
    for r in revs:
        t = tdoc_list.get(r["wg_doc"], {})
        chain.append({"rev": r["rev"], "tdoc": r["wg_doc"], "meeting": r["wg_meeting"], "status": r["wg_status"],
                      "tsg": f"{r['tsg_doc']} {r['tsg_status']}".strip(), "source": r["wg_source"],
                      "revision_of": t.get("Is revision of", ""), "revised_to": t.get("Revised to", ""),
                      # the portal's remarks contain HTML line breaks: turn them into "; "
                      "remarks": "; ".join(x.strip() for x in re.split(r"(?:<br\s*/?>)+", t.get("Secretary Remarks", ""))
                                           if x.strip())})
    return chain


# ---- the LLM step ----------------------------------------------------------------------------------

SYSTEM = (
    "You summarise the 3GPP meeting discussion of ONE change request (CR) for a UE modem team, using ONLY "
    "the numbered passages given (from chair notes and meeting reports). Do not use outside knowledge. "
    "Every claim must name the passage id it comes from. If the passages show no positions, return empty lists.\n"
    'Reply with ONE JSON object only:\n'
    '{"support": [{"who": ["Company"], "text": "what they said", "source": "P1"}],\n'
    ' "concerns": [{"who": ["Company"], "text": "the concern and why", "resolved": "yes|no|unknown", "source": "P2"}],\n'
    ' "changes": [{"text": "what changed between revisions", "source": "P3"}],\n'
    ' "outcome": {"text": "agreed / revised to ... / postponed / not pursued", "source": "P1"},\n'
    ' "headline": {"text": "one line for a busy lead, e.g. Concern from Vendor C, resolved in rev 1", "sources": ["P2"]}}'
)


def build_prompt(cr: dict, passages: list[Passage]) -> str:
    head = f"CR: TS {cr['spec']} CR {cr['cr_no']} rev {cr['rev']} - {cr['title']} (source: {cr['wg_source']})"
    return head + "\n\n" + "\n\n".join(f"[{p.id}] ({p.source})\n{p.text}" for p in passages)


def validate(answer: str, ids: set[str]) -> tuple[dict, int]:
    """Keep only claims whose source id is in `ids`. Returns (clean summary, number dropped)."""
    m = re.search(r"\{.*\}", answer or "", re.S)
    if not m:
        raise ValueError("no JSON object in the answer")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON: {exc.msg}") from exc
    dropped = 0
    out = {"support": [], "concerns": [], "changes": [], "outcome": None, "headline": None}
    for kind in ("support", "concerns", "changes"):
        for c in data.get(kind) or []:
            if not isinstance(c, dict) or str(c.get("source", "")).strip() not in ids or not c.get("text"):
                dropped += 1
                continue
            item = {"text": str(c["text"])[:400], "source": str(c["source"]).strip()}
            if kind != "changes":
                item["who"] = [str(w)[:60] for w in (c.get("who") or [])][:12]
            if kind == "concerns":
                item["resolved"] = str(c.get("resolved") or "unknown").lower()
            out[kind].append(item)
    o = data.get("outcome")
    if isinstance(o, dict) and o.get("text"):
        if str(o.get("source", "")).strip() in ids:
            out["outcome"] = {"text": str(o["text"])[:300], "source": str(o["source"]).strip()}
        else:
            dropped += 1
    h = data.get("headline")
    if isinstance(h, dict) and h.get("text"):
        src = [str(s).strip() for s in (h.get("sources") or [])]
        if src and all(s in ids for s in src):
            out["headline"] = {"text": str(h["text"])[:200], "sources": src}
        else:
            dropped += 1
    return out, dropped


# ---- run-level step ------------------------------------------------------------------------------

@dataclass
class DiscussionStats:
    summarised: int = 0
    passages_only: int = 0
    no_discussion: int = 0
    cached: int = 0
    dropped_claims: int = 0
    failed: list[str] = field(default_factory=list)
    meeting_errors: list[str] = field(default_factory=list)

    @property
    def summary_line(self) -> str:
        return (f"Discussions: {self.summarised} summarised, {self.passages_only} passages only (no AI), "
                f"{self.no_discussion} with no recorded discussion, {self.cached} unchanged, "
                f"{self.dropped_claims} claims dropped (no valid source), {len(self.failed)} failed"
                + (f"; meeting problems: {'; '.join(self.meeting_errors)}" if self.meeting_errors else ""))


def discuss(store, cfg, keys: list[tuple[str, str, str]], source: MeetingSource, client=None,
            force: bool = False) -> DiscussionStats:
    """Build or refresh the discussion of each CR (newest revision of each key's CR). Never raises."""
    stats = DiscussionStats()
    seen_cr = set()
    account_problem = False
    for key in keys:
        if (key[0], key[1]) in seen_cr:
            continue
        seen_cr.add((key[0], key[1]))
        revs = [dict(r) for r in store.db.execute(
            "SELECT * FROM cr WHERE spec=? AND cr_no=? ORDER BY CASE WHEN rev='-' THEN -1 "
            "ELSE CAST(rev AS INTEGER) END", (key[0], key[1]))]
        if not revs:
            continue
        cr = revs[-1]
        k = (cr["spec"], cr["cr_no"], cr["rev"])
        tdocs = {r["wg_doc"] for r in revs if r["wg_doc"]}
        docs, tlist = [], {}
        for mtg in dict.fromkeys(r["wg_meeting"] for r in revs if r["wg_meeting"] and r["wg_doc"]):
            any_tdoc = next(r["wg_doc"] for r in revs if r["wg_meeting"] == mtg and r["wg_doc"])
            m = source.meeting(store, mtg, any_tdoc)
            if m.error and m.error not in stats.meeting_errors:
                stats.meeting_errors.append(f"{mtg}: {m.error}")
            docs += m.docs
            tlist.update(m.tdoc_list)
        passages = find_passages(tdocs, docs)
        chain = revision_chain(revs, tlist)
        user = build_prompt(cr, passages)
        h = hashlib.sha256(f"{PROMPT_VERSION}\n{SYSTEM}\n{user}\n{json.dumps(chain)}".encode()).hexdigest()[:16]
        old = store.db.execute("SELECT * FROM cr_discussion WHERE spec=? AND cr_no=? AND rev=?", k).fetchone()
        have_client = client is not None and not account_problem
        if (not force and old and old["input_hash"] == h
                and (old["status"] != "passages only" or not have_client) and old["status"] != "AI unavailable"):
            stats.cached += 1
            continue
        summary, status, err, model = None, NO_DISCUSSION, None, ""
        if passages and have_client:
            try:
                summary, dropped = validate(client.complete(SYSTEM, [{"role": "user", "content": user}]),
                                            {p.id for p in passages})
                stats.dropped_claims += dropped
                status, model = "ok", getattr(client, "model", "")
                stats.summarised += 1
            except Exception as exc:  # noqa: BLE001
                status, err = "AI unavailable", f"{type(exc).__name__}: {exc}"[:500]
                stats.failed.append(f"{cr['spec']} CR {cr['cr_no']}: {err}")
                account_problem = getattr(exc, "account_level", False)
        elif passages:
            status = "passages only"
            stats.passages_only += 1
        else:
            stats.no_discussion += 1
        store.db.execute(
            "INSERT OR REPLACE INTO cr_discussion (spec, cr_no, rev, json, sources, chain, model, prompt_version, "
            "input_hash, status, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*k, json.dumps(summary) if summary else None, json.dumps([asdict(p) for p in passages]),
             json.dumps(chain), model, PROMPT_VERSION, h, status, err,
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
        store.db.commit()
    return stats


def discussion_view(row) -> Optional[dict]:
    """A cr_discussion row for templates: summary, passages by id, chain, status."""
    if row is None:
        return None
    passages = json.loads(row["sources"] or "[]")
    return {"status": row["status"], "error": row["error"], "model": row["model"], "created_at": row["created_at"],
            "summary": json.loads(row["json"]) if row["json"] else None,
            "passages": passages, "by_id": {p["id"]: p for p in passages},
            "chain": json.loads(row["chain"] or "[]")}


def headline(view: Optional[dict]) -> str:
    """One line for the lead email ("" if none)."""
    if not view:
        return ""
    if view["status"] == NO_DISCUSSION:
        return "No recorded discussion."
    s = view.get("summary") or {}
    h = s.get("headline")
    return h["text"] if h else ""
