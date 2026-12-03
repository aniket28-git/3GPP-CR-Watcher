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


def weekly_run(cfg: Config, fetcher: Fetcher, specs: list[str], progress: Progress = _noop,
               digest: bool = True) -> RunResult:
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
