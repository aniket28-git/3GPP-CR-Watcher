"""The two jobs that change the database, shared by the CLI and the web UI.

    backfill()    store today's state as the baseline (no events)
    weekly_run()  fetch, diff, record events, write the digest

Both accept an optional `progress(message, done, total)` callback so the
web UI can show a live progress bar. A callback is just a function passed
as an argument (like a function pointer in C).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

import requests

from cr_watcher.config import Config
from cr_watcher.diff import Event, diff_spec
from cr_watcher.enrich import EnrichStats, TDocDownloader, enrich
from cr_watcher.discussions import DiscussionStats, MeetingSource, discuss
from cr_watcher.narrative import NarrativeStats, build_narratives
from cr_watcher.notify import NotifyStats, notify_run
from cr_watcher.routing import RouteStats, route_all
from cr_watcher.summarize import AiStats, LlmClient, make_client, summarize
from cr_watcher.fetch import Fetcher, FetchResult
from cr_watcher.parse import ParseError
from cr_watcher.report import write_digest
from cr_watcher.store import Store
from cr_watcher.tags import TagRules

log = logging.getLogger("cr_watcher")

# Errors that make one spec fail without stopping the whole run.
SPEC_ERRORS = (requests.RequestException, ParseError, FileNotFoundError, OSError)

Progress = Callable[[str, int, int], None]  # (message, specs done, specs total)


def _noop(message: str, done: int, total: int) -> None:
    pass


@dataclass
class RunResult:
    run_id: int
    kind: str                                   # 'backfill' or 'run'
    specs_done: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    baselined: list[str] = field(default_factory=list)  # specs seen for the first time
    incomplete: list[str] = field(default_factory=list)  # specs where the portal hid some rows
    covers: Optional[EnrichStats] = None                # Phase 7 cover-sheet step
    ai: Optional[AiStats] = None                        # Phase 8 AI step
    routing: Optional[RouteStats] = None                # Phase 9 routing step
    mail: Optional[NotifyStats] = None                  # Phase 10 email step
    narrative: Optional[NarrativeStats] = None          # Phase 11 overview narrative
    discussions: Optional[DiscussionStats] = None       # Phase 12 who said what
    digest: Optional[Path] = None


def fetch_specs(fetcher: Fetcher, specs: list[str],
                progress: Progress = _noop) -> Iterator[tuple[str, Optional[FetchResult], Optional[str]]]:
    """Generator: yields (spec, result, error) one spec at a time."""
    total = len(specs)
    for i, spec in enumerate(specs):
        progress(f"Fetching {spec} ...", i, total)
        t0 = time.time()
        try:
            res = fetcher.fetch_spec(spec)
        except SPEC_ERRORS as exc:
            log.error("%s: FAILED - %s", spec, exc)
            yield spec, None, f"{spec}: {type(exc).__name__}: {exc}"
            continue
        log.info("%s: %d rows from %d/%d pages in %.0f s%s",
                 spec, len(res.records), res.pages_fetched, res.total_pages, time.time() - t0,
                 " (with per-release pass)" if res.sliced else "")
        yield spec, res, None


def _incomplete_note(res: FetchResult) -> str | None:
    if not res.missing:
        return None
    return (f"{res.spec}: incomplete - the 3GPP portal did not send {res.missing} of "
            f"{res.total_items} rows; changes to those CRs may be missed this week")


def backfill(cfg: Config, fetcher: Fetcher, specs: list[str], progress: Progress = _noop) -> RunResult:
    rules = TagRules(cfg.tag_rules)
    with Store(cfg.db_path) as st:
        result = RunResult(run_id=st.start_run("backfill"), kind="backfill")
        for spec, res, err in fetch_specs(fetcher, specs, progress):
            if err:
                result.errors.append(err)
                continue
            st.upsert(res.records)
            st.replace_rule_tags(res.records, rules)
            result.specs_done.append(spec)
            note = _incomplete_note(res)
            if note:
                result.incomplete.append(note)
        st.finish_run(result.run_id, result.specs_done, result.errors + result.incomplete)
    progress("Baseline stored", len(specs), len(specs))
    return result


def newest_first(col: str) -> str:
    """SQL ORDER BY terms for "newest WG TDoc first", fair across working groups.

    TDoc numbers have different lengths per group (C1-266796 has 6 digits, R2-2609555
    has 7), so comparing them as text - or even as numbers - puts one group first.
    Instead each TDoc is ranked inside its own group (prefix before the dash) by its
    number, and the ranks are interleaved: the newest TDoc of every group, then the
    second newest of every group, and so on. "Newest 30" therefore includes RAN1, RAN2
    and CT1 CRs alike.

    SQL idiom: ROW_NUMBER() OVER (PARTITION BY g ORDER BY x) numbers the rows 1, 2, 3 ...
    separately for each value of g (like a per-group counter); SQLite allows it in ORDER BY.
    """
    group = f"substr({col}, 1, instr({col}, '-'))"
    number = f"CAST(substr({col}, instr({col}, '-') + 1) AS INTEGER)"
    return f"ROW_NUMBER() OVER (PARTITION BY {group} ORDER BY {number} DESC), {number} DESC"


def make_downloader(cfg: Config, fetcher: Fetcher) -> TDocDownloader:
    """TDoc downloader matching the fetcher: offline runs look for saved zips instead.

    Offline folders searched: DIR, DIR/coversheets and DIR/../coversheets, so both
    tests/fixtures and tests/fixtures/week2 find tests/fixtures/coversheets.
    """
    if fetcher.offline_dir is None:
        return TDocDownloader(cfg, session=fetcher.session)
    d = fetcher.offline_dir
    return TDocDownloader(cfg, offline_dirs=[d, d / "coversheets", d.parent / "coversheets"])


def run_ai(st: Store, cfg: Config, keys: list, llm: Optional[LlmClient], progress: Progress = _noop,
           n_specs: int = 0) -> AiStats:
    """The AI step: builds the client from config unless one is given (tests pass a fake)."""
    client, why = (llm, "") if llm is not None else make_client(cfg)
    if client is None:
        return AiStats(off_reason=why)
    progress(f"AI summaries for {len(keys)} CRs ...", n_specs, n_specs)
    return summarize(st, cfg, keys, client)


def make_meeting_source(cfg: Config, fetcher: Fetcher) -> MeetingSource:
    """Meeting documents: the network, or for offline runs DIR/discussions or DIR/../discussions."""
    if fetcher.offline_dir is None:
        return MeetingSource(cfg, session=fetcher.session)
    d = fetcher.offline_dir
    return MeetingSource(cfg, offline_dir=d / "discussions" if (d / "discussions").exists() else d.parent / "discussions")


def event_keys(events: list[Event]) -> list[tuple[str, str, str]]:
    """Keys of new CRs and new revisions, in order, without duplicates."""
    # dict.fromkeys keeps insertion order and drops repeats - an ordered set.
    return list(dict.fromkeys((e.spec, e.cr_no, e.rev) for e in events if e.event in ("new", "revised")))


def weekly_run(cfg: Config, fetcher: Fetcher, specs: list[str], progress: Progress = _noop,
               digest: bool = True, downloader: Optional[TDocDownloader] = None,
               llm: Optional[LlmClient] = None, smtp_factory=None,
               meetings: Optional[MeetingSource] = None) -> RunResult:
    rules = TagRules(cfg.tag_rules)
    with Store(cfg.db_path) as st:
        result = RunResult(run_id=st.start_run("run"), kind="run")
        for spec, res, err in fetch_specs(fetcher, specs, progress):
            if err:
                result.errors.append(err)
                continue
            note = _incomplete_note(res)
            if note:
                result.incomplete.append(note)
            prev = st.load_spec(spec)
            if not prev:
                # Spec never seen (e.g. just added to config): baseline it quietly.
                log.info("%s: no stored state - stored as baseline, no events", spec)
                st.upsert(res.records)
                st.replace_rule_tags(res.records, rules)
                result.specs_done.append(spec)
                result.baselined.append(spec)
                continue

            events, superseded = diff_spec(prev, res.records)
            if res.complete:
                gone = set(prev) - {r.key for r in res.records} - set(superseded)
                if gone:
                    log.info("%s: %d stored rows no longer listed (ignored)", spec, len(gone))
            st.delete_keys(superseded)
            st.upsert(res.records)
            st.replace_rule_tags(res.records, rules)
            st.add_events(result.run_id, events)
            result.events += events
            result.specs_done.append(spec)
            log.info("%s: %d events", spec, len(events))

        # Phase 7: cover sheets of new CRs / revisions. Problems are stored per CR
        # (cr_cover.status/error) and shown in the digest; they never fail the run.
        keys = event_keys(result.events)
        if cfg.enrich_covers and keys:
            progress(f"Reading {len(keys)} cover sheets ...", len(specs), len(specs))
            result.covers = enrich(st, cfg, keys, downloader or make_downloader(cfg, fetcher))
            log.info("%s", result.covers.summary_line)

        # Phase 8: AI summary + impact per layer, only for CRs with a readable cover sheet.
        if keys:
            result.ai = run_ai(st, cfg, keys, llm, progress, len(specs))
            log.info("%s", result.ai.summary_line)

        # Phase 9: route this run's CRs, and re-route every CR routed before, so an edited
        # owners.yaml takes effect on the next run. Rules are cheap; the LLM is only asked
        # (for a suggestion) when no rule matches and none was suggested for this file version.
        route_keys = list(dict.fromkeys(keys + list(st.routes_by_key().keys())))
        if route_keys:
            client = llm if llm is not None else make_client(cfg)[0]
            result.routing = route_all(st, cfg, route_keys, client)
            log.info("%s", result.routing.summary_line)

        # Phase 11: AI narrative per generation for the overview (from this run's AI summaries)
        if keys:
            client = llm if llm is not None else make_client(cfg)[0]
            result.narrative = build_narratives(st, cfg, result.run_id, client)
            log.info("%s", result.narrative.summary_line)

        # Phase 12: discussions (chair notes, meeting reports) of this run's new CRs / revisions
        if keys and cfg.discussions is not False:
            progress(f"Reading meeting notes for {len(keys)} CRs ...", len(specs), len(specs))
            client = llm if llm is not None else make_client(cfg)[0]
            result.discussions = discuss(st, cfg, keys, meetings or make_meeting_source(cfg, fetcher), client)
            log.info("%s", result.discussions.summary_line)

        # Phase 10: lead emails, High alerts, reminders, owner overview (preview files by default)
        if cfg.mail_opt("enabled", True) is not False:
            progress("Writing emails ...", len(specs), len(specs))
            result.mail = notify_run(st, cfg, result.run_id, keys, smtp_factory=smtp_factory)
            log.info("%s", result.mail.summary_line)

        st.finish_run(result.run_id, result.specs_done, result.errors + result.incomplete)
        if digest:
            progress("Writing digest ...", len(specs), len(specs))
            result.digest = write_digest(st, cfg, result.run_id)
    progress("Done", len(specs), len(specs))
    return result


def retag(cfg: Config) -> dict:
    """Recompute rule tags for every stored CR (after editing tag_rules). No network."""
    rules = TagRules(cfg.tag_rules)
    counts: dict[str, int] = {}
    with Store(cfg.db_path) as st:
        for spec in st.specs_in_db():
            recs = list(st.load_spec(spec).values())
            st.replace_rule_tags(recs, rules)
            counts[spec] = len(recs)
    return counts


def covers(cfg: Config, downloader: TDocDownloader, specs: Optional[list[str]] = None,
           limit: int = 50, retry: bool = False, progress: Progress = _noop) -> EnrichStats:
    """Read cover sheets for stored CRs that have none yet (newest WG TDoc first).

    Used by `python -m cr_watcher covers` to fill in CRs from before Phase 7.
    retry=True also re-tries rows stored as 'not available' (e.g. after installing LibreOffice).
    """
    skip = ("ok", "partial") if retry else ("ok", "partial", "not available")
    marks = ",".join("?" for _ in skip)
    sql = (f"SELECT c.spec, c.cr_no, c.rev FROM cr c LEFT JOIN cr_cover v "
           f"ON v.spec=c.spec AND v.cr_no=c.cr_no AND v.rev=c.rev "
           f"WHERE c.wg_doc <> '' AND (v.status IS NULL OR v.status NOT IN ({marks}))")
    args: list = list(skip)
    if specs:
        sql += f" AND c.spec IN ({','.join('?' for _ in specs)})"
        args += specs
    # Newest first, interleaved across working groups (see newest_first).
    sql += f" ORDER BY {newest_first('c.wg_doc')} LIMIT ?"
    args.append(limit)
    with Store(cfg.db_path) as st:
        keys = [tuple(r) for r in st.db.execute(sql, args).fetchall()]
        return enrich(st, cfg, keys, downloader, progress=progress, force=retry)


def reparse_covers(cfg: Config, progress: Progress = _noop) -> EnrichStats:
    """Re-read every stored cover sheet from the TDoc cache (no network).

    Run after the parser improves: `python -m cr_watcher covers --reparse`.
    CRs whose zip is not in data/cache/tdocs are left as they are.
    """
    cache = cfg.cache_dir / "tdocs"
    with Store(cfg.db_path) as st:
        keys = [k for k, row in st.covers_by_key().items()
                if row["wg_doc"] and (cache / f"{row['wg_doc']}.zip").exists()]
        # offline_dirs=[] means "offline": only the cache is used, nothing is downloaded.
        return enrich(st, cfg, keys, TDocDownloader(cfg, offline_dirs=[]), progress=progress, force=True)


def summarize_stored(cfg: Config, llm: Optional[LlmClient] = None, specs: Optional[list[str]] = None,
                     limit: int = 20, force: bool = False, progress: Progress = _noop) -> AiStats:
    """AI-summarise stored CRs that have a readable cover sheet but no current AI result.

    Newest WG TDoc first. Used by `python -m cr_watcher summarize`, e.g. for the Phase 8
    check of 20 summaries with a team lead. force=True re-asks even for cached results.
    """
    client, why = (llm, "") if llm is not None else make_client(cfg)
    if client is None:
        return AiStats(off_reason=why)
    sql = ("SELECT v.spec, v.cr_no, v.rev FROM cr_cover v LEFT JOIN cr_ai a "
           "ON a.spec=v.spec AND a.cr_no=v.cr_no AND a.rev=v.rev "
           "WHERE v.status IN ('ok', 'partial') AND (? OR a.status IS NULL OR a.status <> 'ok')")
    args: list = [1 if force else 0]
    if specs:
        sql += f" AND v.spec IN ({','.join('?' for _ in specs)})"
        args += specs
    sql += f" ORDER BY {newest_first('v.wg_doc')} LIMIT ?"
    args.append(limit)
    with Store(cfg.db_path) as st:
        keys = [tuple(r) for r in st.db.execute(sql, args).fetchall()]
        return summarize(st, cfg, keys, client, progress=progress, force=force)


def route_stored(cfg: Config, llm: Optional[LlmClient] = None, limit: int = 200,
                 use_ai: bool = True) -> RouteStats:
    """Route the newest stored CRs that have a cover sheet (for `python -m cr_watcher route`)."""
    client = (llm if llm is not None else make_client(cfg)[0]) if use_ai else None
    with Store(cfg.db_path) as st:
        keys = [tuple(r) for r in st.db.execute(
            f"SELECT spec, cr_no, rev FROM cr_cover ORDER BY {newest_first('wg_doc')} LIMIT ?",
            (limit,)).fetchall()]
        keys = list(dict.fromkeys(keys + list(st.routes_by_key().keys())))
        return route_all(st, cfg, keys, client)


def emails_for_run(cfg: Config, run_id: Optional[int] = None, smtp_factory=None) -> NotifyStats:
    """Build the emails of a past run again (default: the latest run) - e.g. after editing owners.yaml."""
    with Store(cfg.db_path) as st:
        run_id = run_id or st.latest_run_id("run")
        keys = [] if run_id is None else list(dict.fromkeys(
            (r["spec"], r["cr_no"], r["rev"]) for r in st.events_for_run(run_id) if r["event"] in ("new", "revised")))
        return notify_run(st, cfg, run_id, keys, smtp_factory=smtp_factory)


def narrative_for_run(cfg: Config, run_id: Optional[int] = None, llm: Optional[LlmClient] = None,
                      force: bool = False) -> NarrativeStats:
    """(Re)build the overview narrative of a run (default: latest)."""
    client, why = (llm, "") if llm is not None else make_client(cfg)
    if client is None:
        return NarrativeStats(off_reason=why)
    with Store(cfg.db_path) as st:
        run_id = run_id or st.latest_run_id("run")
        if run_id is None:
            return NarrativeStats(off_reason="no finished run yet")
        return build_narratives(st, cfg, run_id, client, force=force)


def discussions_stored(cfg: Config, fetcher: Fetcher, limit: int = 30, force: bool = False,
                       llm: Optional[LlmClient] = None, use_ai: bool = True) -> DiscussionStats:
    """Discussions for the `limit` newest stored CRs (by WG TDoc), e.g. for the 10-CR check of Phase 12.

    `limit` counts CRs, not revisions: a discussion belongs to a CR's newest revision and covers
    all its revisions, so several revisions of one CR would otherwise use up the limit.
    """
    client = (llm if llm is not None else make_client(cfg)[0]) if use_ai else None
    with Store(cfg.db_path) as st:
        rows = st.db.execute(
            "SELECT spec, cr_no, rev FROM cr WHERE wg_doc <> '' AND wg_meeting <> '' "
            f"ORDER BY {newest_first('wg_doc')}")
        keys, seen = [], set()
        for spec, cr_no, rev in rows:          # first `limit` distinct CRs in that order
            if (spec, cr_no) not in seen:
                seen.add((spec, cr_no))
                keys.append((spec, cr_no, rev))
                if len(keys) == limit:
                    break
        return discuss(st, cfg, keys, make_meeting_source(cfg, fetcher), client, force=force)
