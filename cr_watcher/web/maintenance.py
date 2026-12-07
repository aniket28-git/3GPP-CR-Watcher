"""Phase 12.1: the command-line maintenance steps as buttons on the Settings page.

Each step here is exactly what one CLI command does (`covers`, `summarize`, `route`,
`discussions`, `narrative`, `emails`, `retag`), calling the same service.py function,
so the web UI no longer needs a .bat file per step. The steps run as background jobs
through JobManager (web/jobs.py), one at a time, with the same live progress box as
"Run now" on the dashboard.

A Task is a small description of one button: its label, help text and which options
(limit, "no AI", "retry") the form shows. run_task() reads those options from the
POSTed form, clamps them to safe ranges and calls the matching service function.

Python idiom: a dict of key -> Task works like a const lookup table of structs in C;
`dataclass(frozen=True)` makes each Task read-only after it is built.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from cr_watcher.config import Config
from cr_watcher.fetch import Fetcher
from cr_watcher import service

Progress = Callable[[str, int, int], None]


@dataclass(frozen=True)
class Task:
    key: str               # value of the form field "kind", e.g. "covers"
    label: str             # button text
    help: str              # one line under the button
    network: bool          # downloads from 3GPP (shown as a hint)
    uses_ai: bool          # asks the LLM unless "no AI" is ticked
    limit: Optional[int] = None      # default of the "how many" box; None = no box
    max_limit: int = 0               # upper bound accepted from the form
    no_ai_option: bool = False       # show the "no AI" tick box
    retry_option: bool = False       # show the "retry not available" tick box (covers only)


TASKS: dict[str, Task] = {t.key: t for t in [
    Task("covers", "Read cover sheets",
         "Download and read the cover sheet and text changes of stored CRs that have none yet, newest first.",
         network=True, uses_ai=False, limit=50, max_limit=500, retry_option=True),
    Task("reparse", "Re-read cached cover sheets",
         "Parse every downloaded CR again from the cache: cover sheet and the exact text changes. No downloads.",
         network=False, uses_ai=False),
    Task("summarize", "AI summaries",
         "Ask the AI for a summary and impact per UE layer for CRs with a cover sheet but no summary yet.",
         network=False, uses_ai=True, limit=20, max_limit=200),
    Task("route", "Re-route",
         "Apply owners.yaml and product.yaml again to the newest CRs (after editing them). Reassignments are kept.",
         network=False, uses_ai=True, limit=200, max_limit=2000, no_ai_option=True),
    Task("discussions", "Read meeting notes",
         "Find what the chair notes and meeting reports say about the newest CRs; AI summary unless 'no AI'.",
         network=True, uses_ai=True, limit=30, max_limit=300, no_ai_option=True),
    Task("narrative", "Rebuild overview narrative",
         "Write the AI bullets of the weekly overview again for the latest weekly run.",
         network=False, uses_ai=True),
    Task("emails", "Rebuild emails",
         "Build the latest weekly run's lead emails again (preview files in the outbox unless SMTP is on).",
         network=False, uses_ai=False),
    Task("revisits", "Send revisit reminders",
         "Email leads whose Monitor revisit date has come (each date once). The daily task does this every morning.",
         network=False, uses_ai=False),
    Task("retag", "Re-tag all CRs",
         "Recompute generation, layer and feature tags for every stored CR (after editing tag_rules). No downloads.",
         network=False, uses_ai=False),
]}


def read_params(task: Task, form) -> dict:
    """Options for `task` from a POSTed form, clamped: bad or missing numbers fall back to the default."""
    params: dict = {}
    if task.limit is not None:
        try:
            n = int(form.get("limit", task.limit))
        except (TypeError, ValueError):
            n = task.limit
        params["limit"] = max(1, min(n, task.max_limit))
    if task.no_ai_option:
        params["no_ai"] = form.get("no_ai") in ("1", "on", "true")
    if task.retry_option:
        params["retry"] = form.get("retry") in ("1", "on", "true")
    return params


def run_task(key: str, cfg: Config, fetcher: Fetcher, params: dict, progress: Progress) -> dict:
    """Run one maintenance step; returns {"summary": str, "problems": [str], "off": str}.

    `off` is non-empty when the AI part could not run (no key, no credit, no weekly run yet);
    the step's other work, if any, is still done and reported in `summary`.
    """
    limit, no_ai, retry = params.get("limit"), params.get("no_ai", False), params.get("retry", False)
    if key == "covers":
        s = service.covers(cfg, service.make_downloader(cfg, fetcher), limit=limit, retry=retry, progress=progress)
        return {"summary": _cap(s.summary_line), "problems": s.problems, "off": ""}
    if key == "reparse":
        s = service.reparse_covers(cfg, progress=progress)
        return {"summary": _cap(s.summary_line), "problems": s.problems, "off": ""}
    if key == "summarize":
        s = service.summarize_stored(cfg, limit=limit, progress=progress)
        return {"summary": s.summary_line, "problems": s.failed, "off": s.off_reason}
    if key == "route":
        s = service.route_stored(cfg, limit=limit, use_ai=not no_ai)
        return {"summary": s.summary_line, "problems": [s.error] if s.error else [], "off": ""}
    if key == "discussions":
        s = service.discussions_stored(cfg, fetcher, limit=limit, use_ai=not no_ai)
        return {"summary": s.summary_line, "problems": s.failed, "off": ""}
    if key == "narrative":
        s = service.narrative_for_run(cfg, force=True)    # "rebuild" = write again even if cached
        return {"summary": s.summary_line, "problems": s.failed, "off": s.off_reason}
    if key == "emails":
        s = service.emails_for_run(cfg)
        return {"summary": s.summary_line, "problems": [s.error] if s.error else [], "off": ""}
    if key == "revisits":
        from cr_watcher.notify import send_revisits
        from cr_watcher.store import Store
        with Store(cfg.db_path) as st:
            s = send_revisits(st, cfg)
        return {"summary": s.summary_line, "problems": [s.error] if s.error else [], "off": ""}
    if key == "retag":
        counts = service.retag(cfg)
        return {"summary": f"Re-tagged {sum(counts.values()):,} CR revisions in {len(counts)} specs",
                "problems": [], "off": ""}
    raise KeyError(key)


def _cap(text: str) -> str:
    """'cover sheets: 3 read ...' -> 'Cover sheets: 3 read ...' (the CLI capitalises these lines too)."""
    return text[:1].upper() + text[1:] if text else text
