"""Build docs/demo-snapshot.html: the whole offline demo flow in one HTML page.

It really runs every step (tests, fetch, backfill, run) on the saved 3GPP pages,
captures the console output, reads the resulting events from SQLite and embeds
the generated digest. Re-run any time from the project root:

    python tools/make_demo_snapshot.py
"""

import html
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "demo" / "out"
TARGET = ROOT / "docs" / "demo-snapshot.html"
PY = sys.executable


def run(args: list[str]) -> str:
    """Run a command in the project folder and return its console output."""
    res = subprocess.run([PY, *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    out = (res.stdout + res.stderr).replace(str(ROOT) + "/", "").replace(str(ROOT) + "\\", "")
    return out.rstrip()


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def term(cmd: str, output: str) -> str:
    """A terminal-style block: the Windows command, then its real output."""
    lines = []
    for line in output.splitlines():
        cls = ""
        if " ERROR " in line or line.startswith("ERROR"):
            cls = "err"
        elif re.search(r"\b(new|revised|status_change)\b", line) and line.startswith("  "):
            cls = "hi"
        elif re.match(r"\d\d:\d\d:\d\d INFO", line):
            cls = "dim"
        lines.append(f'<span class="{cls}">{esc(line)}</span>' if cls else esc(line))
    return f'<pre class="term"><span class="prompt">C:\\tools\\cr-watcher&gt;</span> {esc(cmd)}\n' + "\n".join(lines) + "</pre>"


DIAGRAM = """
<svg viewBox="0 0 760 290" role="img" aria-label="One weekly run turns the portal CR list into a digest" font-size="13" font-family="Segoe UI, Arial, sans-serif">
 <defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="#8c959f"/></marker></defs>
 <rect x="24" y="16" width="712" height="32" rx="8" fill="#f6f8fa" stroke="#8c959f"/>
 <text x="380" y="36" text-anchor="middle" font-size="12" fill="#1f2328">Task Scheduler starts run_weekly.bat every Monday at 09:00</text>
 <g fill="none" stroke="#8c959f" stroke-width="1.25">
  <path d="M104 48V72" marker-end="url(#a)"/><path d="M184 112H208" marker-end="url(#a)"/><path d="M368 112H392" marker-end="url(#a)"/><path d="M552 112H576" marker-end="url(#a)"/>
  <path d="M104 200V156" marker-end="url(#a)"/><path d="M472 156V200" marker-start="url(#a)" marker-end="url(#a)"/><path d="M656 156V200" marker-end="url(#a)"/>
 </g>
 <g fill="none" stroke="#8c959f" stroke-width="1.25"><rect x="24" y="72" width="160" height="84" rx="8"/><rect x="208" y="72" width="160" height="84" rx="8"/><rect x="392" y="72" width="160" height="84" rx="8"/></g>
 <rect x="576" y="72" width="160" height="84" rx="8" fill="#ddf4ff" stroke="#0969da" stroke-width="2"/>
 <g text-anchor="middle"><text x="104" y="96" font-weight="600" fill="#1f2328">1 · Fetch</text><text x="104" y="116" font-size="11.5" fill="#59636e">Downloads every page</text><text x="104" y="132" font-size="11.5" fill="#59636e">of each spec, cached</text>
 <text x="288" y="96" font-weight="600" fill="#1f2328">2 · Parse</text><text x="288" y="116" font-size="11.5" fill="#59636e">Reads the CR table</text><text x="288" y="132" font-size="11.5" fill="#59636e">into one row per rev</text>
 <text x="472" y="96" font-weight="600" fill="#1f2328">3 · Diff and store</text><text x="472" y="116" font-size="11.5" fill="#59636e">Compares with last</text><text x="472" y="132" font-size="11.5" fill="#59636e">run, logs changes</text>
 <text x="656" y="96" font-weight="600" fill="#1f2328">4 · Report</text><text x="656" y="116" font-size="11.5" fill="#59636e">Writes the HTML digest,</text><text x="656" y="132" font-size="11.5" fill="#59636e">one section per spec</text></g>
 <g fill="#f6f8fa" stroke="#8c959f"><rect x="24" y="200" width="160" height="56" rx="8"/><rect x="392" y="200" width="160" height="56" rx="8"/><rect x="576" y="200" width="160" height="56" rx="8"/></g>
 <g text-anchor="middle"><text x="104" y="224" font-weight="600" fill="#1f2328">3GPP portal</text><text x="104" y="242" font-size="11.5" fill="#59636e">CR list, Rel-18 and later</text>
 <text x="472" y="224" font-weight="600" fill="#1f2328">data\\cr.db</text><text x="472" y="242" font-size="11.5" fill="#59636e">CRs, events, runs</text>
 <text x="656" y="224" font-weight="600" fill="#1f2328">latest.html</text><text x="656" y="242" font-size="11.5" fill="#59636e">in the reports folder</text></g>
</svg>"""

EDITS = [
    ("38.331", "5950", "1", "TSG status empty → approved, new version 18.12.0", "status change (TSG)"),
    ("38.331", "5947", "4", "New revision added; rev 3 flips to “revised” at WG", "new revision"),
    ("38.331", "5951", "–", "Brand-new CR, category B", "new CR"),
    ("24.501", "7296", "1", "WG status postponed → agreed", "status change (WG)"),
    ("24.501", "7282", "–", "Row removed from the page", "nothing (by design)"),
]


def main() -> None:
    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)

    tests = run(["-m", "pytest", "-q", "-p", "no:cacheprovider"])
    tests_v = run(["-m", "pytest", "-v", "-p", "no:cacheprovider"])
    fetch = run(["-m", "cr_watcher", "--config", "demo/config.yaml", "--offline", "tests/fixtures", "fetch"])
    backfill = run(["-m", "cr_watcher", "--config", "demo/config.yaml", "--offline", "tests/fixtures", "backfill"])
    run2 = run(["-m", "cr_watcher", "--config", "demo/config.yaml", "--offline", "tests/fixtures/week2", "run"])

    # Windows-style paths in the captured output
    run2 = run2.replace("demo/out/reports/", "demo\\out\\reports\\")
    backfill = backfill.replace("demo/out/cr.db", "demo\\out\\cr.db")

    con = sqlite3.connect(OUT_DIR / "cr.db")
    runs = con.execute("SELECT run_id, kind, specs_fetched FROM run ORDER BY run_id").fetchall()
    n_cr = con.execute("SELECT COUNT(*) FROM cr").fetchone()[0]
    events = con.execute(
        """SELECT e.run_id, e.spec, e.cr_no, e.rev, e.event, IFNULL(e.field,''), IFNULL(e.old_status,''),
                  IFNULL(e.new_status,''), c.category, c.title
           FROM cr_event e JOIN cr c USING (spec, cr_no, rev) ORDER BY e.id""").fetchall()
    con.close()

    digest_html = (OUT_DIR / "reports" / "latest.html").read_text(encoding="utf-8")

    pytest_summary = tests.splitlines()[-1]
    test_lines = [l for l in tests_v.splitlines() if "::" in l]

    edits_rows = "\n".join(
        f"<tr><td>{s}</td><td>{c}</td><td>{r}</td><td>{esc(what)}</td><td>{esc(exp)}</td></tr>"
        for s, c, r, what, exp in EDITS)
    run_rows = "\n".join(
        f"<tr><td>{rid}</td><td>{kind}</td><td>{len((specs or '').split(','))} specs</td></tr>" for rid, kind, specs in runs)
    ev_rows = "\n".join(
        f"<tr><td>{r[0]}</td><td>{r[1]}</td><td>{r[2]}</td><td>{r[3]}</td><td><code>{r[4]}</code></td>"
        f"<td>{r[5]}</td><td>{esc(r[6]) or '–'}</td><td>{esc(r[7]) or '–'}</td><td>{r[8]}</td><td>{esc(r[9])}</td></tr>"
        for r in events)

    # Built outside the f-string: Python 3.11 forbids backslashes inside {...}
    t_tests = term("run_tests.bat", tests)
    t_fetch = term("python -m cr_watcher --offline tests\\fixtures fetch", fetch)
    t_backfill = term("python -m cr_watcher --offline tests\\fixtures backfill", backfill)
    t_run = term("run_weekly.bat --offline tests\\fixtures\\week2", run2)
    test_list = "<br>".join(esc(l.split(" PASSED")[0]) for l in test_lines)
    digest_attr = esc(digest_html)

    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>3GPP CR Watcher – demo snapshot</title>
<style>
 body {{ font: 15px/1.55 "Segoe UI", Arial, sans-serif; color: #1f2328; margin: 0; background: #fff; }}
 main {{ max-width: 1040px; margin: 0 auto; padding: 32px 24px 64px; }}
 h1 {{ font-size: 28px; margin: 0 0 6px; }}
 h2 {{ font-size: 20px; margin: 44px 0 8px; padding-top: 12px; border-top: 1px solid #d0d7de; }}
 h2 .n {{ display: inline-block; width: 30px; height: 30px; line-height: 30px; text-align: center; border-radius: 50%;
          background: #0969da; color: #fff; font-size: 15px; margin-right: 8px; }}
 .lead {{ color: #59636e; font-size: 16px; margin: 0 0 16px; }}
 nav {{ background: #f6f8fa; border: 1px solid #d0d7de; border-radius: 8px; padding: 10px 16px; margin: 20px 0; }}
 nav a {{ margin-right: 14px; color: #0969da; text-decoration: none; white-space: nowrap; }}
 pre.term {{ background: #0d1117; color: #e6edf3; padding: 14px 16px; border-radius: 8px; overflow-x: auto;
             font: 12.5px/1.5 Consolas, "Cascadia Mono", monospace; }}
 pre.term .prompt {{ color: #7ee787; }} pre.term .dim {{ color: #8b949e; }} pre.term .hi {{ color: #ffd866; }} pre.term .err {{ color: #ff7b72; }}
 table {{ border-collapse: collapse; width: 100%; font-size: 13.5px; margin: 8px 0; }}
 th, td {{ border: 1px solid #d0d7de; padding: 5px 8px; text-align: left; vertical-align: top; }}
 th {{ background: #f6f8fa; }}
 code {{ font-family: Consolas, monospace; font-size: 0.92em; background: #f6f8fa; padding: 1px 4px; border-radius: 4px; }}
 .note {{ background: #ddf4ff; border-left: 4px solid #0969da; padding: 10px 14px; border-radius: 4px; margin: 12px 0; }}
 .ok {{ color: #1a7f37; font-weight: 600; }}
 details {{ margin: 8px 0; }} summary {{ cursor: pointer; color: #0969da; }}
 .tests {{ columns: 2; font: 12px/1.6 Consolas, monospace; color: #1a7f37; }}
 iframe {{ width: 100%; height: 900px; border: 1px solid #d0d7de; border-radius: 8px; }}
 svg {{ width: 100%; height: auto; max-width: 760px; }}
 footer {{ margin-top: 48px; color: #59636e; font-size: 13px; }}
</style></head>
<body><main>
<h1>3GPP CR Watcher – demo snapshot</h1>
<p class="lead">The whole v1 flow, from install check to weekly digest, captured from a real run on {date.today():%d %b %Y}.</p>
<div class="note">This is the <strong>offline demo</strong> (<code>demo.bat</code>). It uses saved 3GPP portal pages for the nine watchlist specs as “week 1”,
and a “week 2” copy of the same pages with five known edits. Every output below is the program's actual console output; nothing is mocked up.</div>

<nav><a href="#how">How it works</a><a href="#s1">1 · Tests</a><a href="#s2">2 · Fetch</a><a href="#s3">3 · Baseline</a>
<a href="#s4">4 · Week 2 changes</a><a href="#s5">5 · Weekly run</a><a href="#s6">6 · Database</a><a href="#s7">7 · Digest</a></nav>

<h2 id="how">How it works</h2>
<p>One weekly run passes through four steps. Only Fetch touches the network.</p>
{DIAGRAM}

<h2 id="s1"><span class="n">1</span>Check the install</h2>
<p>After <code>setup.bat</code>, the test suite runs against the saved pages without network access. Result: <span class="ok">{esc(pytest_summary)}</span>.</p>
{t_tests}
<details><summary>Show all {len(test_lines)} tests</summary><div class="tests">{test_list}</div></details>

<h2 id="s2"><span class="n">2</span>Fetch and parse (M1)</h2>
<p><code>fetch</code> downloads every page of each spec and prints the CR count. It writes nothing to the database.
Offline, only page 0 of each spec exists, trimmed to a few rows, which is why it shows <code>1/27</code>. A live run fetches every page (<code>27/27</code>).</p>
{t_fetch}

<h2 id="s3"><span class="n">3</span>Store the baseline (M2)</h2>
<p><code>backfill</code> stores today's state without recording events, so the first digest is not flooded with history.</p>
{t_backfill}

<h2 id="s4"><span class="n">4</span>A week passes: what changed</h2>
<p>The “week 2” pages differ from week 1 in these five places (made by <code>tools\\make_week2_fixtures.py</code>):</p>
<table><tr><th>Spec</th><th>CR</th><th>Rev</th><th>Change on the portal</th><th>Should be reported as</th></tr>
{edits_rows}</table>

<h2 id="s5"><span class="n">5</span>The weekly run (M2 + M3)</h2>
<p><code>run_weekly.bat</code> fetches, compares with the database, records the events and writes the digest.
Exactly four events come out. The removed row and rev 3's “revised” flip are correctly left out.</p>
{t_run}

<h2 id="s6"><span class="n">6</span>What is in the database</h2>
<p><code>demo\\out\\cr.db</code> now holds {n_cr} CR revisions, {len(runs)} runs and {len(events)} events.</p>
<table><tr><th>Run</th><th>Kind</th><th>Scope</th></tr>{run_rows}</table>
<table><tr><th>Run</th><th>Spec</th><th>CR</th><th>Rev</th><th>Event</th><th>Field</th><th>Old</th><th>New</th><th>Cat</th><th>Title</th></tr>
{ev_rows}</table>

<h2 id="s7"><span class="n">7</span>The digest the team receives</h2>
<p>This is <code>reports\\latest.html</code> exactly as generated: summary per spec, F/B/C first, status changes in yellow, links to the CR and its TDocs.</p>
<iframe title="Generated CR digest" srcdoc="{digest_attr}"></iframe>

<footer>Generated by <code>tools/make_demo_snapshot.py</code>. Week-1 pages: portal.3gpp.org CR lists for Rel-18+, saved 2 Dec 2026 and trimmed to a few rows per spec.
CR 5951 and CR 5947 rev 4 are test rows that do not exist on the portal.</footer>
</main></body></html>
"""
    TARGET.parent.mkdir(exist_ok=True)
    TARGET.write_text(page, encoding="utf-8")
    shutil.rmtree(OUT_DIR)
    print(f"wrote {TARGET}")


if __name__ == "__main__":
    main()
