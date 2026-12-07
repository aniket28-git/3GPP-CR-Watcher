"""Phase 7: read the cover sheet of every new or revised CR.

Pipeline for one CR revision (spec, cr_no, rev) with WG TDoc e.g. R2-2509476:

    TDocDownloader.get_zip()      portal DownloadTDoc link -> JS redirect -> zip on the
                                  3GPP FTP server; cached for good in data/cache/tdocs/
    pick_word_file()              the .docx (or legacy .doc) inside the zip
    doc_to_docx()                 .doc only: LibreOffice headless, if installed
    parse_cover()                 the CR form's cover table, read by its row labels
    -> CoverSheet                 stored in the cr_cover table (store.py)

What the spike found (3 Dec 2026, 16 real TDocs from RAN1, RAN2 and CT1):
  * DownloadTDoc.aspx returns a 1 KB HTML page whose JavaScript sets
    window.location.href to the zip on www.3gpp.org/ftp/... - we follow it ourselves.
  * Every zip held one .docx with the CR form (CR-Form-v12.x). Table 0 is the header
    (spec, CR, rev, current version), table 1 "Proposed change affects", table 2 the
    cover sheet proper: one row per label ("Reason for change:", ...).
  * Some values sit inside Word content controls / fields, which python-docx's
    cell.text skips, so text is read from every <w:t> element directly.
  * RAN CRs put their "Impact analysis" at the end of "Summary of change"; we split it
    off into impact_analysis. A separate "Isolated Impact Analysis" row is used if present.

Rule: one bad document never stops a run - every problem becomes a status + error text.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

import requests

from cr_watcher.config import Config

log = logging.getLogger(__name__)

TDOC_DOWNLOAD = "https://portal.3gpp.org/ngppapp/DownloadTDoc.aspx?contributionUid={}"
JS_REDIRECT = re.compile(r"location\.href\s*=\s*'([^']+)'")
# Only follow redirects to 3GPP's own servers (the page is fetched over the internet).
ALLOWED_HOSTS = re.compile(r"^https?://(www\.|portal\.)?3gpp\.org/", re.I)

# Status values stored in cr_cover.status
OK = "ok"                    # reason and summary both found
PARTIAL = "partial"          # cover table found, but reason or summary empty
NOT_AVAILABLE = "not available"  # nothing we can read (e.g. .doc without LibreOffice)
ERROR = "error"              # download or parse failed - retried on the next run
DONE_STATUSES = (OK, PARTIAL, NOT_AVAILABLE)   # not retried automatically
NO_WG_TDOC = "no WG TDoc listed on the portal (e.g. a TSG-level revision)"

# Word XML namespace. In the .docx XML every element name looks like
# '{http://schemas.openxmlformats.org/...}t'; W + "t" builds that name.
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class CoverError(Exception):
    """Anything that stops us reading one cover sheet. `status` says how to store it."""

    def __init__(self, message: str, status: str = ERROR):
        super().__init__(message)
        self.status = status


# ---- result ---------------------------------------------------------------------------------

@dataclass
class OtherSpec:
    """One row of the 'Other specs affected' box."""
    kind: str                 # "Other core specifications", "Test specifications", "O&M Specifications"
    affected: Optional[bool]  # True = Y ticked, False = N ticked, None = neither
    refs: str = ""            # e.g. "TS/TR 38.306 CR 1397" ("" when only the form's placeholder)


@dataclass
class CoverSheet:
    reason: str = ""
    summary: str = ""
    consequences: str = ""
    clauses: str = ""
    other_specs: list[OtherSpec] = field(default_factory=list)
    impact_analysis: str = ""
    cover_date: str = ""
    source_file: str = ""     # name of the Word file inside the zip

    @property
    def status(self) -> str:
        return OK if (self.reason and self.summary) else PARTIAL

    def missing_note(self) -> str:
        """Which main fields are empty, for the digest's problem box."""
        empty = [n for n, v in (("reason", self.reason), ("summary", self.summary),
                                ("consequences", self.consequences)) if not v]
        return (", ".join(empty) + " left empty on the cover sheet by the author") if empty else "complete"

    def other_specs_json(self) -> str:
        # asdict() turns a dataclass into a plain dict, so json can serialise it.
        return json.dumps([asdict(o) for o in self.other_specs], ensure_ascii=False)


# ---- download -------------------------------------------------------------------------------

class TDocDownloader:
    """Get a TDoc zip: cache first, then (unless offline) the 3GPP servers.

    TDoc zips never change once uploaded, so the cache has no expiry.
    offline_dirs: folders searched for <TDoc>.zip instead of the network (tests, demo).
    """

    def __init__(self, cfg: Config, session: Optional[requests.Session] = None,
                 offline_dirs: Optional[list[Path]] = None):
        self.cfg = cfg
        self.cache_dir = cfg.cache_dir / "tdocs"
        self.offline_dirs = offline_dirs
        self._session = session
        self._last_request = 0.0

    @property
    def session(self) -> requests.Session:
        # Created on first use, so offline runs never build a network session.
        if self._session is None:
            from cr_watcher.fetch import make_session  # local import avoids an import cycle
            self._session = make_session(self.cfg)
        return self._session

    def _get(self, url: str) -> requests.Response:
        wait = self.cfg.request_delay_s - (time.time() - self._last_request)
        if wait > 0:
            time.sleep(wait)            # be polite: one request every request_delay_s
        log.info("GET %s", url)
        resp = self.session.get(url, timeout=self.cfg.timeout_s)
        self._last_request = time.time()
        resp.raise_for_status()
        return resp

    def _get_first(self, urls: list[str]) -> bytes:
        """Body of the first URL that answers; re-raises the last error if none does."""
        last: Exception | None = None
        for url in urls:
            try:
                return self._get(url).content
            except requests.HTTPError as exc:
                last = exc
                log.info("%s failed (%s), trying the next spelling", url, exc)
        assert last is not None
        raise last

    def get_zip(self, tdoc: str) -> bytes:
        if not tdoc:
            raise CoverError(NO_WG_TDOC, NOT_AVAILABLE)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", tdoc):
            raise CoverError(f"unusable WG TDoc number {tdoc!r}", NOT_AVAILABLE)
        cached = self.cache_dir / f"{tdoc}.zip"
        if cached.exists():
            return cached.read_bytes()
        if self.offline_dirs is not None:
            for d in self.offline_dirs:
                if (d / f"{tdoc}.zip").exists():
                    return (d / f"{tdoc}.zip").read_bytes()
            raise CoverError(f"offline run: no saved copy of {tdoc}.zip", NOT_AVAILABLE)

        try:
            resp = self._get(TDOC_DOWNLOAD.format(tdoc))
            body = resp.content
            if body[:2] != b"PK":                       # not a zip yet: expect the JS redirect page
                m = JS_REDIRECT.search(resp.text)
                if not m:
                    raise CoverError(f"portal gave no file for {tdoc} (no redirect in the page)")
                url = m.group(1)
                if not ALLOWED_HOSTS.match(url):
                    raise CoverError(f"portal redirected {tdoc} to an unexpected host: {url}")
                body = self._get_first(redirect_candidates(url))
        except requests.RequestException as exc:
            raise CoverError(f"download failed: {type(exc).__name__}: {exc}") from exc
        if body[:2] != b"PK":                           # zip files start with the bytes "PK"
            raise CoverError(f"{tdoc}: downloaded file is not a zip")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(body)
        return body


def redirect_candidates(url: str) -> list[str]:
    """URLs to try for one redirect target.

    Seen 3 Dec 2026: the portal sent C1-266608 to ".../Docs/C1-266608+.zip" and the
    3GPP server answered 403. A raw '+' in a path is refused by some IIS setups, so
    we also try it percent-encoded (%2B) and, last, without the '+'.
    """
    if "+" not in url:
        return [url]
    head, _, name = url.rpartition("/")
    return [url, f"{head}/{name.replace('+', '%2B')}", f"{head}/{name.replace('+', '')}"]


def redirect_target(html: str) -> Optional[str]:
    """The zip URL inside the portal's redirect page (None if there is none)."""
    m = JS_REDIRECT.search(html)
    return m.group(1) if m else None


# ---- zip -> Word file -----------------------------------------------------------------------

def pick_word_file(zip_bytes: bytes, tdoc: str = "") -> tuple[str, bytes]:
    """Return (name, bytes) of the Word file in a TDoc zip.

    A zip sometimes holds extra files (a clean copy, an annex); prefer the one whose
    name contains the TDoc number, then .docx over .doc, then the larger file.
    """
    try:
        z = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise CoverError(f"broken zip: {exc}") from exc
    with z:
        words = [i for i in z.infolist()
                 if i.filename.lower().endswith((".docx", ".doc")) and not i.filename.startswith("__MACOSX")
                 and not os.path.basename(i.filename).startswith("~$")]   # skip Word lock files
        if not words:
            names = ", ".join(i.filename for i in z.infolist()) or "empty"
            raise CoverError(f"no Word file in the zip ({names})", NOT_AVAILABLE)

        def rank(i: zipfile.ZipInfo) -> tuple:
            # sort key: tuples compare element by element, like comparing structs field by field
            return (tdoc.lower() not in i.filename.lower(), not i.filename.lower().endswith(".docx"),
                    -i.file_size)

        best = sorted(words, key=rank)[0]
        return best.filename, z.read(best)


def find_soffice(cfg: Optional[Config] = None) -> Optional[str]:
    """Path to LibreOffice's soffice program, or None if it is not installed."""
    configured = getattr(cfg, "soffice_path", None) if cfg else None
    if configured and Path(configured).exists():
        return str(configured)
    found = shutil.which("soffice") or shutil.which("soffice.exe")
    if found:
        return found
    for p in (r"C:\Program Files\LibreOffice\program\soffice.exe",
              r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"):
        if Path(p).exists():
            return p
    return None


def doc_to_docx(doc_bytes: bytes, soffice: Optional[str], timeout_s: float = 120) -> bytes:
    """Convert a legacy .doc to .docx with LibreOffice (headless = no window)."""
    if not soffice:
        raise CoverError("legacy .doc file and LibreOffice (soffice) is not installed - "
                         "install LibreOffice or set soffice_path in config.yaml", NOT_AVAILABLE)
    # TemporaryDirectory is deleted automatically when the `with` block ends.
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "cover.doc"
        src.write_bytes(doc_bytes)
        # A private profile dir lets this run while the user has LibreOffice open.
        profile = Path(tmp, "profile").as_uri()
        cmd = [soffice, f"-env:UserInstallation={profile}", "--headless",
               "--convert-to", "docx", "--outdir", tmp, str(src)]
        try:
            subprocess.run(cmd, capture_output=True, timeout=timeout_s, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CoverError(f".doc conversion failed: {exc}") from exc
        out = Path(tmp) / "cover.docx"
        if not out.exists():
            raise CoverError(".doc conversion failed: LibreOffice produced no .docx")
        return out.read_bytes()


# ---- parsing the cover table ----------------------------------------------------------------

def _para_text(p) -> str:
    """Text of one <w:p> paragraph: every <w:t>, plus 'x' for a Wingdings tick (<w:sym>)."""
    parts = []
    for el in p.iter(W + "t", W + "sym", W + "tab"):
        if el.tag == W + "t":
            parts.append(el.text or "")
        elif el.tag == W + "tab":
            parts.append(" ")
        else:
            parts.append("x")
    return " ".join("".join(parts).split())   # split()/join collapses runs of whitespace


def _cell_lines(tc) -> list[str]:
    """Paragraph texts of one table cell (<w:tc>), in order."""
    return [_para_text(p) for p in tc.iter(W + "p")]


def _clean(lines: list[str]) -> str:
    """Join paragraphs with newlines; drop leading/trailing blanks and repeated blank lines."""
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def _label(text: str) -> str:
    """'Reason for change:' -> 'reason for change'"""
    return text.strip().rstrip(":").strip().lower()


LABELS = {
    "reason for change": "reason",
    "summary of change": "summary",
    "consequences if not approved": "consequences",
    "clauses affected": "clauses",
    "isolated impact analysis": "impact_analysis",
    "impact analysis": "impact_analysis",
}
OTHER_SPEC_KINDS = ("other core specifications", "test specifications", "o&m specifications")
# The empty form says "TS/TR ... CR ..." - treat that as "no reference given".
PLACEHOLDER_REF = re.compile(r"^(TS/TR)?[\s.…]*(CR)?[\s.…]*$", re.I)
IMPACT_HEADING = re.compile(r"^\s*(isolated\s+)?impact\s+(analysis|assessment)\b", re.I)
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Seen 3 Dec 2026 (C1-266671): a "docx" that is really a NASCA DRM container.
DRM_MARKER = b"<## NASCA DRM"


# Row labels that only the CR cover table has; used to find it.
COVER_ROW_LABELS = set(LABELS) | {"title", "source to wg", "source to tsg", "work item code", "category",
                                  "other comments", "this cr's revision history"}


def _cover_table(body):
    """The <w:tbl> with the most cover-sheet row labels (table 2 in every TDoc seen so far).

    Counting labels, instead of looking for one row, still finds the table when a
    field such as 'Reason for change' was deleted from the form.
    """
    best, best_hits = None, 0
    for tbl in body.iter(W + "tbl"):
        hits = 0
        for tr in tbl.findall(W + "tr"):
            tcs = tr.findall(W + "tc")
            if tcs and _label(" ".join(_cell_lines(tcs[0]))) in COVER_ROW_LABELS:
                hits += 1
        if hits > best_hits:
            best, best_hits = tbl, hits
    return best if best_hits >= 3 else None


def parse_cover(docx_bytes: bytes) -> CoverSheet:
    """Read the CR cover sheet fields from a .docx. Missing fields stay ""."""
    try:
        import docx  # python-docx
    except ImportError as exc:  # pragma: no cover - requirements.txt installs it
        raise CoverError("python-docx is not installed (run setup.bat)") from exc
    if docx_bytes.startswith(DRM_MARKER):
        raise CoverError("the uploaded Word file is DRM-encrypted (NASCA) by the author's company - "
                         "no tool can read it; open the TDoc from the portal", NOT_AVAILABLE)
    try:
        document = docx.Document(io.BytesIO(docx_bytes))
    except Exception as exc:  # noqa: BLE001 - python-docx raises many types for bad files
        raise CoverError(f"cannot open the Word file: {type(exc).__name__}: {exc}") from exc

    body = document.element.body
    tbl = _cover_table(body)
    if tbl is None:
        raise CoverError("no CR cover sheet found in the Word file", NOT_AVAILABLE)

    cover = CoverSheet()
    fields: dict[str, list[str]] = {}
    # Rows as lists of cell lines, empty rows dropped. Direct rows only: findall() does
    # not descend into nested tables (iter() would).
    rows = [[_cell_lines(tc) for tc in tr.findall(W + "tc")] for tr in tbl.findall(W + "tr")]
    rows = [r for r in rows if any(_clean(c) for c in r)]
    for idx, cells in enumerate(rows):
        texts = [_clean(c) for c in cells]

        # Some forms lose the "Reason for change:" label cell (seen in CT1 CRs C1-266667,
        # C1-266184): an unlabelled row just above "Summary of change" is the reason.
        nxt = rows[idx + 1] if idx + 1 < len(rows) else None
        if (not texts[0] and nxt and _label(_clean(nxt[0])) == "summary of change"
                and "reason" not in fields and any(texts[1:])
                and not any(t.startswith("Use one of the following") for t in texts)):
            fields["reason"] = [line for c in cells[1:] for line in c]
            continue

        # "Date:" sits mid-row ("Work item code: | ... | Date: | 2025-11-21")
        for i, t in enumerate(texts):
            if _label(t) == "date":
                rest = [x for x in texts[i + 1:] if x]
                if rest:
                    m = DATE.search(rest[0])
                    cover.cover_date = m.group(0) if m else rest[0]

        # "Other specs affected" rows: label | Y | N | kind | refs
        kind_idx = next((i for i, t in enumerate(texts) if _label(t) in OTHER_SPEC_KINDS), None)
        if kind_idx is not None and kind_idx >= 2:
            y, n = texts[kind_idx - 2].strip(), texts[kind_idx - 1].strip()
            # Keep real references line by line; drop the form's "TS/TR ... CR ..." filler.
            ref_lines = [line for t in texts[kind_idx + 1:] for line in t.split("\n")]
            refs = "\n".join(line.strip() for line in ref_lines if line.strip() and not PLACEHOLDER_REF.match(line))
            cover.other_specs.append(OtherSpec(
                kind=texts[kind_idx].strip(),
                affected=True if y else (False if n else None),
                refs=refs))
            continue

        key = LABELS.get(_label(texts[0]))
        if key:
            # The value is everything right of the label (normally one merged cell).
            value_lines = [line for c in cells[1:] for line in c]
            fields.setdefault(key, []).extend(value_lines)

    cover.reason = _clean(fields.get("reason", []))
    cover.consequences = _clean(fields.get("consequences", []))
    cover.clauses = _clean(fields.get("clauses", []))
    cover.impact_analysis = _clean(fields.get("impact_analysis", []))

    # Split "Impact analysis ..." off the end of the summary (RAN habit).
    summary = fields.get("summary", [])
    cut = next((i for i, line in enumerate(summary) if IMPACT_HEADING.match(line)), None)
    if cut is not None:
        if not cover.impact_analysis:
            cover.impact_analysis = _clean(summary[cut:])
        summary = summary[:cut]
    cover.summary = _clean(summary)
    return cover


def read_word(zip_bytes: bytes, tdoc: str = "", soffice: Optional[str] = None) -> tuple[str, bytes]:
    """zip bytes -> (Word file name, .docx bytes); a legacy .doc is converted first (raises CoverError)."""
    name, data = pick_word_file(zip_bytes, tdoc)
    if name.lower().endswith(".doc"):
        data = doc_to_docx(data, soffice)
    return name, data


def read_cover(zip_bytes: bytes, tdoc: str = "", soffice: Optional[str] = None) -> CoverSheet:
    """zip bytes -> CoverSheet (raises CoverError)."""
    name, data = read_word(zip_bytes, tdoc, soffice)
    cover = parse_cover(data)
    cover.source_file = name
    return cover


def save_text_changes(store, key, wg_doc: str, docx_bytes: bytes) -> None:
    """Phase 12.4: store the tracked changes of the same Word file. Never raises."""
    from cr_watcher.changes import extract_changes   # local import: changes.py imports this module
    try:
        store.save_changes(key, wg_doc, extract_changes(docx_bytes))
    except Exception as exc:  # noqa: BLE001 - a bad change markup must not lose the cover sheet
        store.save_changes(key, wg_doc, error=f"{type(exc).__name__}: {exc}")
        log.warning("%s CR %s rev %s: tracked changes not read: %s", *key, exc)


# ---- run-level step -------------------------------------------------------------------------

@dataclass
class EnrichStats:
    attempted: int = 0
    ok: int = 0
    partial: int = 0
    skipped: int = 0                                   # already stored earlier
    problems: list[str] = field(default_factory=list)  # one line per CR not read fully

    @property
    def summary_line(self) -> str:
        return (f"cover sheets: {self.ok} read, {self.partial} partial, "
                f"{len(self.problems) - self.partial} not read, {self.skipped} already stored")


Progress = Callable[[str, int, int], None]


def enrich(store, cfg: Config, keys: list[tuple[str, str, str]], downloader: TDocDownloader,
           progress: Optional[Progress] = None, force: bool = False) -> EnrichStats:
    """Read and store the cover sheet of each (spec, cr_no, rev). Never raises for one CR."""
    stats = EnrichStats()
    soffice = find_soffice(cfg)
    rows = store.crs_by_key(keys)
    done = store.covers_by_key(keys)
    have_changes = store.changes_keys()
    total = len(keys)
    for i, key in enumerate(keys):
        cr = rows.get(key)
        if cr is None:
            continue
        old = done.get(key)
        # Skip what we already have for this very TDoc (errors are retried every run).
        # Phase 12.4: a readable cover sheet whose text changes were never read is not skipped.
        missing_changes = old and old["status"] in ("ok", "partial") and key not in have_changes
        if (not force and old and old["status"] in DONE_STATUSES and old["wg_doc"] == cr["wg_doc"]
                and not missing_changes):
            stats.skipped += 1
            continue
        if progress:
            progress(f"Cover sheet {cr['wg_doc']} ({key[0]} CR {key[1]})", i, total)
        stats.attempted += 1
        label = f"{key[0]} CR {key[1]} rev {key[2]} ({cr['wg_doc'] or 'no TDoc'})"
        try:
            if not cr["wg_doc"]:
                raise CoverError(NO_WG_TDOC, NOT_AVAILABLE)
            zbytes = downloader.get_zip(cr["wg_doc"])
            name, data = read_word(zbytes, cr["wg_doc"], soffice)
            cover = parse_cover(data)
            cover.source_file = name
            store.save_cover(key, cr["wg_doc"], cover.status, cover=cover)
            save_text_changes(store, key, cr["wg_doc"], data)
            if cover.status == OK:
                stats.ok += 1
            else:
                stats.partial += 1
                stats.problems.append(f"{label}: partial - {cover.missing_note()}")
        except CoverError as exc:
            store.save_cover(key, cr["wg_doc"], exc.status, error=str(exc))
            stats.problems.append(f"{label}: {exc.status} - {exc}")
            log.warning("%s: %s", label, exc)
        except Exception as exc:  # noqa: BLE001 - "never fail the run because of one document"
            store.save_cover(key, cr["wg_doc"], ERROR, error=f"{type(exc).__name__}: {exc}")
            stats.problems.append(f"{label}: error - {type(exc).__name__}: {exc}")
            log.exception("%s: unexpected error", label)
    return stats
