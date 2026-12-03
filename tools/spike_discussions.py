"""Phase 12 spike: what do chair notes, meeting reports and TDoc lists look like?

Run ONCE on a PC that can reach 3gpp.org (your Windows PC):

    .venv\\Scripts\\python tools\\spike_discussions.py

For the latest RAN2 and CT1 meetings in data/cr.db it:
  1. finds the meeting's FTP folder (from the portal redirect of one of its TDocs),
  2. lists that folder and its sub-folders (2 levels), saving the listings,
  3. downloads the TDoc list (.xlsx), the meeting report and any chair-notes files
     (at most 12 files and 40 MB per meeting, 2 s apart),
into tests/fixtures/discussions/<meeting>/ and writes SPIKE.txt there. Nothing else changes.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cr_watcher.config import load_config        # noqa: E402
from cr_watcher.fetch import make_session        # noqa: E402

PORTAL = "https://portal.3gpp.org/ngppapp/DownloadTDoc.aspx?contributionUid={}"
JS_REDIRECT = re.compile(r"location\.href\s*=\s*'([^']+)'")
OUT = ROOT / "tests" / "fixtures" / "discussions"
WANT = re.compile(r"tdoc[_ ]?list|report|chair|notes|minutes", re.I)
SKIP_DIRS = re.compile(r"^(docs|lsin|lsout|Docs)$", re.I)       # thousands of TDocs: not listed
MAX_FILES, MAX_BYTES = 12, 40 * 1024 * 1024


class Links(HTMLParser):
    """Collects <a href> of an FTP-style directory page."""
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)


# The 3GPP FTP web listing: files are <a class="file" href=...>, folders are <a  href=...>
# with no class and no trailing "/" (found in the first spike run).
ROW_LINK = re.compile(r'<a\s+(class="file"\s+)?href="(https?://[^"]+)"')


def listing(session, url):
    """(html, [(full_url, is_dir)]) for one listing page, rows of the file table only."""
    r = session.get(url, timeout=90)
    r.raise_for_status()
    body = r.text.split("<tbody>", 1)[-1].split("</tbody>", 1)[0]
    base = url.rstrip("/") + "/"
    out = []
    for cls, href in ROW_LINK.findall(body):
        if href.rstrip("/").startswith(base.rstrip("/")) and href.rstrip("/") != base.rstrip("/"):
            out.append((href, not cls))
    return r.text, out


def main() -> int:
    cfg = load_config()
    s = make_session(cfg)
    db = sqlite3.connect(cfg.db_path)
    report = [f"Phase 12 spike, {time.strftime('%Y-%m-%d %H:%M')}", ""]
    for prefix in ("RAN2#", "CT1#"):
        mtg, tdoc = db.execute(
            "SELECT wg_meeting, MAX(wg_doc) FROM cr WHERE wg_meeting LIKE ? GROUP BY wg_meeting "
            "ORDER BY CAST(substr(wg_meeting, ?) AS INTEGER) DESC, wg_meeting DESC LIMIT 1",
            (prefix + "%", len(prefix) + 1)).fetchone()
        report.append(f"== {mtg} (via {tdoc})")
        r = s.get(PORTAL.format(tdoc), timeout=90)
        m = JS_REDIRECT.search(r.text)
        if not m:
            report.append("   no redirect found")
            continue
        folder = m.group(1).rsplit("/Docs/", 1)[0] + "/"
        report.append(f"   meeting folder: {folder}")
        dest = OUT / re.sub(r"[^A-Za-z0-9_-]+", "_", mtg)
        dest.mkdir(parents=True, exist_ok=True)
        files, bytes_done = [], 0
        queue = [(folder, 0)]
        while queue:
            url, depth = queue.pop(0)
            time.sleep(cfg.request_delay_s)
            try:
                html, entries = listing(s, url)
            except Exception as exc:   # noqa: BLE001 - a spike reports everything
                report.append(f"   LIST FAILED {url}: {exc}")
                continue
            name = unquote(url[len(folder):]).strip("/").replace("/", "__") or "_root"
            (dest / f"listing_{name}.html").write_text(html, encoding="utf-8")
            report.append(f"   [{depth}] {unquote(url[len(folder):]) or '/'}: {len(entries)} entries")
            for e, is_dir in entries:
                rel = unquote(e[len(folder):])
                if is_dir:
                    sub = rel.strip("/").split("/")[-1]
                    report.append(f"        dir  {rel}")
                    if depth < 2 and not SKIP_DIRS.match(sub):
                        queue.append((e.rstrip("/") + "/", depth + 1))
                else:
                    report.append(f"        file {rel}")
                    if WANT.search(rel):
                        files.append(e)
        # Keep the newest version of each report (v00..v05 -> v05) and every chair-notes file.
        def version(u):
            m = re.search(r"v(\d+)\.\w+$", u)
            return int(m.group(1)) if m else -1
        reports = [f for f in files if re.search(r"report", f, re.I)]
        others = [f for f in files if f not in reports]
        if reports:
            newest = max(reports, key=version)
            reports = [newest] if version(newest) >= 0 else reports
        files = (reports + others)[:MAX_FILES]
        for f in files:
            time.sleep(cfg.request_delay_s)
            try:
                r = s.get(f, timeout=180)
                r.raise_for_status()
            except Exception as exc:   # noqa: BLE001
                report.append(f"   DOWNLOAD FAILED {f}: {exc}")
                continue
            if bytes_done + len(r.content) > MAX_BYTES:
                report.append(f"   skipped (size cap) {f}")
                continue
            bytes_done += len(r.content)
            fn = unquote(f.rsplit("/", 1)[-1])
            (dest / fn).write_bytes(r.content)
            report.append(f"   saved {fn} ({len(r.content)} bytes)")
        report.append("")
    text = "\n".join(report)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "SPIKE.txt").write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
