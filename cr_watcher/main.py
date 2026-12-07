"""Command-line interface.

    python -m cr_watcher fetch      M1: download + parse, print CR count per spec (no DB)
    python -m cr_watcher backfill   M2: store today's state as the baseline (no events)
    python -m cr_watcher run        M2+M3: fetch, diff, record events, write the HTML digest
    python -m cr_watcher report     M3: re-render the digest for a past run
    python -m cr_watcher ui         local web UI in your browser (http://127.0.0.1:8765)
    python -m cr_watcher retag      recompute generation/layer/feature tags (no network)
    python -m cr_watcher covers     Phase 7: read cover sheets of stored CRs that have none yet
    python -m cr_watcher summarize  Phase 8: AI summary + impact per layer for stored CRs
    python -m cr_watcher route      Phase 9: route stored CRs to module leads, pre-filter
    python -m cr_watcher emails     Phase 10: build the lead emails of a run again (preview)
    python -m cr_watcher narrative  Phase 11: (re)build the AI overview narrative of a run
    python -m cr_watcher discussions Phase 12: who said what, from chair notes and reports

Common options: --config FILE, --specs 24.501 38.331, --offline DIR, -v
The real work lives in service.py, so the CLI and the web UI behave identically.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from cr_watcher.config import Config, load_config
from cr_watcher.fetch import Fetcher, FetchResult
from cr_watcher.report import write_digest
from cr_watcher.service import (backfill, covers, fetch_specs, make_downloader, reparse_covers, retag,
                                discussions_stored, emails_for_run, narrative_for_run, route_stored,
                                summarize_stored, weekly_run)
from cr_watcher.store import Store

log = logging.getLogger("cr_watcher")


def setup_logging(cfg: Config, verbose: bool) -> None:
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(cfg.db_path.parent / "cr-watcher.log", encoding="utf-8"),
        ],
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # quiet the web server's request log


# ---- commands ----------------------------------------------------------------

def cmd_fetch(cfg: Config, fetcher: Fetcher, specs: list[str]) -> int:
    results: list[FetchResult] = []
    errors: list[str] = []
    for spec, res, err in fetch_specs(fetcher, specs):
        if err:
            errors.append(err)
        else:
            results.append(res)

    print()
    print(f"{'Spec':<8} {'Pages':>7} {'CR rows':>8} {'Portal':>8}  Newest CR")
    print("-" * 78)
    for r in results:
        newest = max(r.records, key=lambda x: (int(x.cr_no) if x.cr_no.isdigit() else -1, x.rev_num), default=None)
        label = f"CR {newest.cr_no} rev {newest.rev} ({newest.release}) {newest.title[:34]}" if newest else "-"
        pages = f"{r.pages_fetched}/{r.total_pages}"
        print(f"{r.spec:<8} {pages:>7} {len(r.records):>8} {r.total_items:>8}  {label}")
    total = sum(len(r.records) for r in results)
    print("-" * 78)
    print(f"{'Total':<8} {'':>7} {total:>8}")
    for e in errors:
        print("ERROR", e)
    return 2 if errors else 0


def cmd_backfill(cfg: Config, fetcher: Fetcher, specs: list[str]) -> int:
    res = backfill(cfg, fetcher, specs)
    with Store(cfg.db_path) as st:
        n = st.count()
    print(f"\nBaseline stored (run #{res.run_id}): {n} CR revisions for {len(res.specs_done)} specs in {cfg.db_path}")
    for w in res.incomplete:
        print("WARNING", w)
    for e in res.errors:
        print("ERROR", e)
    return 2 if res.errors else 0


def cmd_run(cfg: Config, fetcher: Fetcher, specs: list[str], digest: bool = True) -> int:
    res = weekly_run(cfg, fetcher, specs, digest=digest)
    print(f"\nRun #{res.run_id}: {len(res.events)} events")
    for e in res.events:
        extra = f"  {e.field.upper()}: {e.old or '-'} -> {e.new or '-'}" if e.event == "status_change" else ""
        print(f"  {e.spec:<7} CR {e.cr_no:<6} rev {e.rev:<2} {e.event:<14}{extra}")
    if res.covers:
        print(f"\n{res.covers.summary_line[0].upper()}{res.covers.summary_line[1:]}")
        for p in res.covers.problems:
            print("  COVER", p)
    if res.ai:
        print(res.ai.summary_line)
        for p in res.ai.failed:
            print("  AI", p)
    if res.routing:
        print(res.routing.summary_line)
    if res.narrative:
        print(res.narrative.summary_line)
    if res.discussions:
        print(res.discussions.summary_line)
    if res.mail:
        print(res.mail.summary_line)
    for w in res.incomplete:
        print("WARNING", w)
    for e in res.errors:
        print("ERROR", e)
    if res.digest:
        print(f"\nDigest: {res.digest}")
    return 2 if res.errors else 0


def cmd_report(cfg: Config, run_id: int | None) -> int:
    with Store(cfg.db_path) as st:
        run_id = run_id or st.latest_run_id("run")
        if not run_id:
            print("No finished 'run' in the database yet - run `python -m cr_watcher run` first.")
            return 1
        out = write_digest(st, cfg, run_id)
        print(f"Digest for run #{run_id}: {out}")
    return 0


def cmd_retag(cfg: Config) -> int:
    counts = retag(cfg)
    if not counts:
        print("The database is empty - run backfill first.")
        return 1
    with Store(cfg.db_path) as st:
        rows = st.db.execute(
            "SELECT kind, value, COUNT(*) FROM cr_tag GROUP BY kind, value ORDER BY kind, COUNT(*) DESC").fetchall()
    print(f"Re-tagged {sum(counts.values())} CR revisions in {len(counts)} specs.\n")
    for kind in ("generation", "layer", "feature"):
        line = ", ".join(f"{v} {n}" for k, v, n in rows if k == kind)
        print(f"  {kind:<11} {line or '-'}")
    return 0


def cmd_covers(cfg: Config, fetcher: Fetcher, specs: list[str] | None, limit: int, retry: bool,
               reparse: bool = False) -> int:
    """Fill in cover sheets for CRs stored before Phase 7 (newest first, `limit` at a time),
    or with reparse=True re-read the stored ones from the cache after a parser fix."""
    def show(msg: str, done: int, total: int) -> None:
        print(f"  [{done + 1}/{total}] {msg}")
    if reparse:
        stats = reparse_covers(cfg, progress=show)
    else:
        stats = covers(cfg, make_downloader(cfg, fetcher), specs=specs, limit=limit, retry=retry, progress=show)
    print(f"\n{stats.summary_line[0].upper()}{stats.summary_line[1:]}")
    for p in stats.problems:
        print("  COVER", p)
    return 0


def cmd_summarize(cfg: Config, specs: list[str] | None, limit: int, force: bool) -> int:
    """AI summaries for stored CRs that have a cover sheet (newest first)."""
    def show(msg: str, done: int, total: int) -> None:
        print(f"  [{done + 1}/{total}] {msg}")
    stats = summarize_stored(cfg, specs=specs, limit=limit, force=force, progress=show)
    print(f"\n{stats.summary_line}")
    for p in stats.failed:
        print("  AI", p)
    return 1 if stats.off_reason else 0


def cmd_route(cfg: Config, limit: int, no_ai: bool) -> int:
    """Route stored CRs and print who gets what."""
    stats = route_stored(cfg, limit=limit, use_ai=not no_ai)
    print(stats.summary_line)
    if stats.error:
        return 1
    with Store(cfg.db_path) as st:
        rows = st.db.execute("SELECT owner, COUNT(*), SUM(prefiltered) FROM cr_route GROUP BY owner "
                             "ORDER BY COUNT(*) DESC").fetchall()
    for owner, n, pre in rows:
        print(f"  {owner:<14} {n:>4} CRs  ({pre} pre-filtered)")
    return 0


def cmd_emails(cfg: Config, run_id: int | None) -> int:
    stats = emails_for_run(cfg, run_id)
    print(stats.summary_line)
    return 1 if stats.error else 0


def cmd_narrative(cfg: Config, run_id: int | None, force: bool) -> int:
    stats = narrative_for_run(cfg, run_id, force=force)
    print(stats.summary_line)
    for f in stats.failed:
        print("  ", f)
    return 1 if stats.off_reason else 0


def cmd_discussions(cfg: Config, fetcher: Fetcher, limit: int, force: bool, no_ai: bool) -> int:
    stats = discussions_stored(cfg, fetcher, limit=limit, force=force, use_ai=not no_ai)
    print(stats.summary_line)
    for f in stats.failed:
        print("  ", f)
    return 0


def cmd_revisits(cfg: Config) -> int:
    """Phase 12.7: email leads whose "Monitor" revisit date has come (no fetch). Run daily."""
    from cr_watcher.notify import send_revisits
    with Store(cfg.db_path) as st:
        stats = send_revisits(st, cfg)
    print(stats.summary_line)
    return 1 if stats.error else 0


def cmd_ui(cfg: Config, args: argparse.Namespace) -> int:
    # Imported here so the CLI still works if Flask is not installed.
    from cr_watcher.web.app import serve
    offline_sources = []
    if args.demo:
        root = Path(__file__).resolve().parent.parent
        offline_sources = [("Demo week 1 (saved pages)", root / "tests" / "fixtures"),
                           ("Demo week 2 (4 known changes)", root / "tests" / "fixtures" / "week2")]
    elif args.offline:
        offline_sources = [(f"Offline: {args.offline}", args.offline.resolve())]
    serve(cfg, config_path=args.config_path, host=args.host, port=args.port,
          open_browser=not args.no_browser, offline_sources=offline_sources, allow_live=not args.demo)
    return 0


# ---- argument parsing ------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m cr_watcher", description="3GPP CR watcher")
    p.add_argument("--config", help="path to config.yaml (default: next to the cr_watcher folder)")
    p.add_argument("--specs", nargs="+", help="override the spec list, e.g. --specs 24.501 38.331 (or 24.501,38.331)")
    p.add_argument("--offline", type=Path, metavar="DIR",
                   help="read saved pages from DIR instead of the network (tests/demo)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch", help="M1: download + parse, print CR count per spec")
    sub.add_parser("backfill", help="store today's state as the baseline (no events)")
    r = sub.add_parser("run", help="fetch, diff, record events, write the digest")
    r.add_argument("--no-digest", action="store_true", help="skip writing the HTML digest")
    rep = sub.add_parser("report", help="re-render the digest of a run")
    rep.add_argument("--run-id", type=int, help="default: latest run")
    sub.add_parser("retag", help="recompute generation/layer/feature tags for all stored CRs")
    cv = sub.add_parser("covers", help="read cover sheets of stored CRs that have none yet (newest first)")
    cv.add_argument("--limit", type=int, default=50, help="at most this many TDocs (default 50, ~2 s each)")
    cv.add_argument("--retry", action="store_true", help="also retry CRs stored as 'not available'")
    cv.add_argument("--reparse", action="store_true",
                    help="re-read all stored cover sheets from data/cache/tdocs (no network), after a parser fix")
    sm = sub.add_parser("summarize", help="AI summary + impact per layer for stored CRs with a cover sheet")
    sm.add_argument("--limit", type=int, default=20, help="at most this many CRs (default 20)")
    sm.add_argument("--force", action="store_true", help="ask again even if a current AI result exists")
    ro = sub.add_parser("route", help="route stored CRs (with a cover sheet) to module leads, pre-filter")
    ro.add_argument("--limit", type=int, default=200, help="newest N CRs with a cover sheet (default 200)")
    ro.add_argument("--no-ai", action="store_true", help="never ask the LLM for an owner suggestion")
    sub.add_parser("revisits", help="email leads whose Monitor revisit date has come (no fetch; run daily)")
    em = sub.add_parser("emails", help="build the lead emails of a run again (preview files unless mail.mode is smtp)")
    em.add_argument("--run-id", type=int, help="default: latest run")
    na = sub.add_parser("narrative", help="(re)build the AI overview narrative of a run")
    na.add_argument("--run-id", type=int, help="default: latest run")
    na.add_argument("--force", action="store_true", help="ask again even if cached")
    di = sub.add_parser("discussions", help="who said what: chair notes / meeting reports for stored CRs")
    di.add_argument("--limit", type=int, default=30, help="newest N CR revisions (default 30)")
    di.add_argument("--force", action="store_true", help="rebuild even if unchanged")
    di.add_argument("--no-ai", action="store_true", help="store the passages only, no LLM summary")
    ui = sub.add_parser("ui", help="start the web UI in your browser")
    ui.add_argument("--host", default="127.0.0.1",
                    help="127.0.0.1 = only this laptop (default); 0.0.0.0 = reachable from the network")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    ui.add_argument("--demo", action="store_true", help="offline demo: saved pages, demo database")
    return p


COMMANDS = {"fetch", "backfill", "run", "report", "ui", "retag", "covers", "summarize", "route", "emails", "narrative", "discussions", "revisits"}


def normalise_specs_arg(argv: list[str]) -> list[str]:
    """Let `--specs 38.300 24.301 fetch` work: argparse would otherwise swallow
    `fetch` as a third spec. The list is folded into one `--specs=38.300,24.301` token."""
    if "--specs" not in argv:
        return argv
    i = argv.index("--specs")
    j = i + 1
    while j < len(argv) and not argv[j].startswith("-") and argv[j] not in COMMANDS:
        j += 1
    return argv[:i] + ["--specs=" + ",".join(argv[i + 1:j])] + argv[j:]


def parse_specs(values: list[str] | None) -> list[str] | None:
    """['38.300,24.301'] or ['38.300', '24.301'] -> ['38.300', '24.301']"""
    if not values:
        return None
    return [s for v in values for s in v.replace(",", " ").split()]


def main(argv: list[str] | None = None) -> int:
    argv = normalise_specs_arg(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(argv)
    if args.command == "ui" and args.demo and not args.config:
        args.config = str(Path(__file__).resolve().parent.parent / "demo" / "config.yaml")
    cfg = load_config(args.config)
    args.config_path = Path(args.config).resolve() if args.config else None
    setup_logging(cfg, args.verbose)
    specs = parse_specs(args.specs) or cfg.specs
    fetcher = Fetcher(cfg, offline_dir=args.offline.resolve() if args.offline else None)

    if args.command == "fetch":
        return cmd_fetch(cfg, fetcher, specs)
    if args.command == "backfill":
        return cmd_backfill(cfg, fetcher, specs)
    if args.command == "run":
        return cmd_run(cfg, fetcher, specs, digest=not args.no_digest)
    if args.command == "report":
        return cmd_report(cfg, args.run_id)
    if args.command == "ui":
        return cmd_ui(cfg, args)
    if args.command == "retag":
        return cmd_retag(cfg)
    if args.command == "discussions":
        return cmd_discussions(cfg, fetcher, args.limit, args.force, args.no_ai)
    if args.command == "narrative":
        return cmd_narrative(cfg, args.run_id, args.force)
    if args.command == "emails":
        return cmd_emails(cfg, args.run_id)
    if args.command == "revisits":
        return cmd_revisits(cfg)
    if args.command == "route":
        return cmd_route(cfg, args.limit, args.no_ai)
    if args.command == "summarize":
        return cmd_summarize(cfg, parse_specs(args.specs), args.limit, args.force)
    if args.command == "covers":
        return cmd_covers(cfg, fetcher, parse_specs(args.specs), args.limit, args.retry, args.reparse)
    return 1
