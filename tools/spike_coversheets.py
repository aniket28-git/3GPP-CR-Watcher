"""Phase 7 spike: download a handful of real CR TDocs and report what comes back.

Run it ONCE on a PC that can reach 3gpp.org (your Windows PC is fine):

    .venv\\Scripts\\python -m pip install python-docx
    .venv\\Scripts\\python tools\\spike_coversheets.py

What it does
  * picks recent CRs from data/cr.db: 2 from RAN2 (R2-), 1 from RAN1 (R1-),
    1 from CT1 (C1-), then tries older LTE CRs until it finds a zip that
    holds a legacy .doc (max 12 tries) - the plan wants one of those too;
  * downloads each WG TDoc from the portal's DownloadTDoc link, 2 s apart;
  * saves the files under tests/fixtures/coversheets/ (used by the tests later);
  * writes a report, tests/fixtures/coversheets/SPIKE.txt: final URL, content
    type, size, zip members and - for .docx - the text of the first table
    (the CR cover sheet) cell by cell.

Nothing is written to data/cr.db. Safe to run twice (files are overwritten).
"""

from __future__ import annotations

import io
import re
import shutil
import sqlite3
import sys
import time
import zipfile
from pathlib import Path

# Make "import cr_watcher" work when the script is started as tools\spike_coversheets.py
# (Python only puts the script's own folder, tools\, on the import path).
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cr_watcher.config import load_config          # noqa: E402  (import after sys.path tweak)
from cr_watcher.fetch import make_session          # noqa: E402

DOWNLOAD = "https://portal.3gpp.org/ngppapp/DownloadTDoc.aspx?contributionUid={}"
# The portal answers with a tiny HTML page whose JavaScript sends the browser on
# to the real zip on the 3GPP FTP server:  window.location.href='https://...zip'
JS_REDIRECT = re.compile(r"location\.href\s*=\s*'([^']+)'")
OUT = ROOT / "tests" / "fixtures" / "coversheets"

# (label, SQL filter, how many) - newest WG document number first
PICKS = [
    ("RAN2 / 38.331", "spec = '38.331' AND wg_doc LIKE 'R2-25%'", 1),
    ("RAN2 / L2 or 38.300", "spec IN ('38.321','38.322','38.323','38.300') AND wg_doc LIKE 'R2-25%'", 1),
    ("RAN1", "wg_doc LIKE 'R1-25%'", 1),
    ("CT1 / 24.501", "spec = '24.501' AND wg_doc LIKE 'C1-25%'", 1),
]
DOC_HUNT = "spec LIKE '36.%' AND wg_doc LIKE 'R2-24%'"   # older LTE CRs: most likely to be .doc


def first_table_dump(data: bytes) -> str:
    """Return the first table of a .docx as 'row | cell | cell' lines."""
    try:
        import docx  # python-docx; imported here so the rest works without it
    except ImportError:
        return "    (python-docx not installed - run: .venv\\Scripts\\python -m pip install python-docx)"
    d = docx.Document(io.BytesIO(data))
    if not d.tables:
        return "    (no tables in the document)"
    lines = [f"    tables in document: {len(d.tables)}; first table {len(d.tables[0].rows)} rows"]
    for i, row in enumerate(d.tables[0].rows):
        # A merged cell shows up once per grid column it spans; drop the repeats.
        cells, last = [], None
        for c in row.cells:
            if c._tc is last:
                continue
            last = c._tc
            cells.append(" ".join(c.text.split())[:90])
        lines.append(f"    r{i:02d}: " + " | ".join(cells))
    return "\n".join(lines)


def fetch_one(session, tdoc: str, report: list[str]) -> str | None:
    """Download one TDoc, save it, append findings to report. Returns 'doc'/'docx'/None."""
    url = DOWNLOAD.format(tdoc)
    try:
        r = session.get(url, timeout=90, allow_redirects=True)
    except Exception as e:  # noqa: BLE001 - a spike reports every failure, whatever its type
        report.append(f"{tdoc}: ERROR {type(e).__name__}: {e}")
        return None
    report.append(f"{tdoc}: HTTP {r.status_code}  final URL {r.url}")
    report.append(f"    content-type {r.headers.get('Content-Type')}  bytes {len(r.content)}"
                  f"  disposition {r.headers.get('Content-Disposition')}")
    if r.status_code != 200:
        return None
    body = r.content
    m = JS_REDIRECT.search(r.text) if body[:2] != b"PK" else None
    if m:                            # follow the JavaScript redirect ourselves
        report.append(f"    JS redirect -> {m.group(1)}")
        time.sleep(2)
        r = session.get(m.group(1), timeout=90)
        body = r.content
        report.append(f"    HTTP {r.status_code}  content-type {r.headers.get('Content-Type')}  bytes {len(body)}")
    if body[:2] != b"PK":           # zip files (and .docx) start with the bytes 'PK'
        (OUT / f"{tdoc}.bin").write_bytes(body)
        report.append(f"    not a zip; first bytes {body[:60]!r}")
        return None
    (OUT / f"{tdoc}.zip").write_bytes(body)
    kind = None
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        for info in z.infolist():
            report.append(f"    member {info.filename}  ({info.file_size} bytes)")
            low = info.filename.lower()
            if low.endswith(".docx") and kind is None:
                kind = "docx"
                report.append(first_table_dump(z.read(info)))
            elif low.endswith(".doc") and kind is None:
                kind = "doc"
    report.append(f"    -> {kind or 'no Word file'}")
    return kind


def main() -> int:
    cfg = load_config()
    OUT.mkdir(parents=True, exist_ok=True)
    session = make_session(cfg)
    db = sqlite3.connect(cfg.db_path)
    report = [f"Phase 7 spike, {time.strftime('%Y-%m-%d %H:%M')}",
              f"soffice on PATH: {shutil.which('soffice') or 'no'}", ""]

    def pick(where: str, n: int) -> list[tuple]:
        return db.execute(
            f"SELECT wg_doc, spec, cr_no, rev, title FROM cr WHERE {where} "
            "ORDER BY wg_doc DESC LIMIT ?", (n,)).fetchall()

    found_doc = False
    for label, where, n in PICKS:
        for tdoc, spec, cr_no, rev, title in pick(where, n):
            report.append(f"== {label}: {spec} CR{cr_no} rev {rev} - {title}")
            kind = fetch_one(session, tdoc, report)
            found_doc |= kind == "doc"      # |= is 'or-equals', like C's |=
            report.append("")
            time.sleep(cfg.request_delay_s)

    if not found_doc:
        for tdoc, spec, cr_no, rev, title in pick(DOC_HUNT, 12):
            report.append(f"== .doc hunt: {spec} CR{cr_no} rev {rev} - {title}")
            kind = fetch_one(session, tdoc, report)
            report.append("")
            time.sleep(cfg.request_delay_s)
            if kind == "doc":
                break

    text = "\n".join(report)
    (OUT / "SPIKE.txt").write_text(text, encoding="utf-8")
    print(text)
    print(f"\nSaved under {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
