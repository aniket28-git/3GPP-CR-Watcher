"""Run a backfill, a weekly run or a maintenance step in a background thread, with live progress.

The browser starts a job with POST /api/run and then asks GET /api/job every
second for progress. Only one job runs at a time (a threading.Lock guards it),
because two runs writing the same SQLite file at once would be confusing.
Phase 12.1 adds the maintenance steps of web/maintenance.py (cover sheets, AI
summaries, routing, ...) as job kinds of their own, sharing that one-at-a-time rule.

Python idiom: threading.Thread(target=f).start() runs f in parallel, similar to
std::thread. `with self._lock:` takes and releases the mutex (std::lock_guard).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from cr_watcher.config import Config
from cr_watcher.fetch import Fetcher
from cr_watcher.service import backfill, weekly_run
from cr_watcher.web.maintenance import TASKS, run_task


class Busy(RuntimeError):
    """A job is already running."""


@dataclass
class Job:
    kind: str                      # 'run', 'backfill' or a maintenance key such as 'covers'
    source: str                    # human label: "3GPP portal (live)" or an offline folder
    state: str = "running"         # running | done | failed
    started: float = field(default_factory=time.time)
    finished: Optional[float] = None
    done: int = 0                  # specs finished
    total: int = 0                 # specs to do
    message: str = "Starting ..."
    log: deque = field(default_factory=lambda: deque(maxlen=300))  # ring buffer of log lines
    result: dict = field(default_factory=dict)
    params: dict = field(default_factory=dict)  # maintenance options (limit, no_ai, retry)

    @property
    def label(self) -> str:
        """Name shown in the progress box."""
        if self.kind in TASKS:
            return TASKS[self.kind].label
        return "Baseline" if self.kind == "backfill" else "Weekly run"

    @property
    def unit(self) -> str:
        """What done/total count: specs for runs, items (CRs, TDocs) for maintenance steps."""
        return "items" if self.kind in TASKS else "specs"

    def to_json(self) -> dict:
        return {
            "kind": self.kind, "label": self.label, "unit": self.unit,
            "source": self.source, "state": self.state,
            "started": self.started, "finished": self.finished,
            "elapsed": round((self.finished or time.time()) - self.started),
            "done": self.done, "total": self.total, "message": self.message,
            "log": list(self.log)[-40:], "result": self.result,
        }


class _JobLogHandler(logging.Handler):
    """Copies every cr_watcher log line into the running job's log."""

    def __init__(self, job: Job):
        super().__init__(level=logging.INFO)
        self.job = job
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.job.log.append(self.format(record))


class JobManager:
    def __init__(self):
        self._lock = threading.Lock()
        self.current: Optional[Job] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def busy(self) -> bool:
        return self.current is not None and self.current.state == "running"

    def start(self, kind: str, cfg: Config, source_label: str, offline_dir: Optional[Path],
              params: Optional[dict] = None) -> Job:
        with self._lock:
            if self.busy:
                raise Busy("a run is already in progress")
            job = Job(kind=kind, source=source_label, total=0 if kind in TASKS else len(cfg.specs),
                      params=dict(params or {}))
            self.current = job
            self._thread = threading.Thread(target=self._work, args=(job, cfg, offline_dir), daemon=True)
            self._thread.start()
            return job

    def wait(self, timeout: float = 60) -> None:
        """Block until the current job ends (used by tests)."""
        if self._thread:
            self._thread.join(timeout)

    def _work(self, job: Job, cfg: Config, offline_dir: Optional[Path]) -> None:
        handler = _JobLogHandler(job)
        logger = logging.getLogger("cr_watcher")
        logger.addHandler(handler)
        if logger.level == logging.NOTSET or logger.level > logging.INFO:
            logger.setLevel(logging.INFO)

        def progress(message: str, done: int, total: int) -> None:
            job.message, job.done, job.total = message, done, total

        try:
            fetcher = Fetcher(cfg, offline_dir=offline_dir)
            if job.kind in TASKS:
                self._work_task(job, cfg, fetcher, progress)
                return
            if job.kind == "backfill":
                res = backfill(cfg, fetcher, cfg.specs, progress)
            else:
                res = weekly_run(cfg, fetcher, cfg.specs, progress)
            counts = {"new": 0, "revised": 0, "status_change": 0}
            for e in res.events:
                counts[e.event] += 1
            job.result = {
                "run_id": res.run_id, "kind": res.kind, "events": len(res.events), "counts": counts,
                "errors": res.errors + res.incomplete, "specs_done": len(res.specs_done), "baselined": res.baselined,
            }
            job.state = "done"
            job.message = "Finished with errors" if res.errors else "Finished"
        except Exception as exc:  # anything unexpected: show it instead of dying silently
            logging.getLogger("cr_watcher").exception("job failed")
            job.state = "failed"
            job.message = f"Failed: {type(exc).__name__}: {exc}"
        finally:
            job.finished = time.time()
            logger.removeHandler(handler)

    @staticmethod
    def _work_task(job: Job, cfg: Config, fetcher: Fetcher, progress) -> None:
        """A maintenance step: same result shape for every step, shown by app.js."""
        out = run_task(job.kind, cfg, fetcher, job.params, progress)
        job.result = {"kind": job.kind, "task": True, "summary": out["summary"],
                      "errors": list(out["problems"]), "off": out["off"]}
        job.state = "done"
        job.message = "Finished with problems" if out["problems"] or out["off"] else "Finished"
