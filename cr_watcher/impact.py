"""Phase 12.6: the impact page - what the tool has done, measured from the database.

Everything here is counted from tables the tool already fills; nothing is estimated
except the "reading time saved", which multiplies the CRs the tool read by a number of
minutes the user types in (default 10) and is labelled as an estimate.

Sections:
  coverage   - specs watched, CR revisions tracked, weekly runs, changes detected
  reading    - cover sheets read, text changes extracted, meeting passages found, AI summaries
  routing    - CRs routed, by rule / AI / fallback, pre-filtered, right first time
  decisions  - decided, still open, waiting more than a week, median days to decide,
               decisions per week (last 8 weeks)
  runs       - changes found per weekly run (last 8 runs)

Python idiom: statistics.median() is the standard-library median; datetime.fromisoformat()
reads the ISO timestamps the store writes ("2026-12-07T05:15:20+00:00").
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone
from typing import Optional

from cr_watcher import decisions as dec
from cr_watcher.queue import collect

DEFAULT_MINUTES = 10          # the user's own estimate of manual reading time per CR; editable on the page
WEEKS = 8


def _t(iso: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def _monday(d: datetime) -> datetime:
    d = d.astimezone(timezone.utc)
    return (d - timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def _bars(rows: list[tuple[str, int]]) -> list[dict]:
    """[(label, n)] -> [{label, n, pct}] with pct relative to the largest n (for HTML bars)."""
    top = max((n for _, n in rows), default=0) or 1
    return [{"label": label, "n": n, "pct": round(100 * n / top)} for label, n in rows]


def compute(store, cfg, owners, minutes: int = DEFAULT_MINUTES, now: Optional[datetime] = None) -> dict:
    db = store.db
    now = now or datetime.now(timezone.utc)
    one = lambda sql, *a: db.execute(sql, a).fetchone()[0] or 0      # noqa: E731 - tiny local helper

    # ---- coverage ----
    runs = db.execute("SELECT run_id, started_at FROM run WHERE kind='run' AND finished_at IS NOT NULL "
                      "ORDER BY run_id").fetchall()
    first = _t(one("SELECT MIN(started_at) FROM run"))
    coverage = {
        "specs": len(cfg.specs), "revisions": one("SELECT COUNT(*) FROM cr"),
        "crs": one("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr)"),
        "weekly_runs": len(runs), "changes": one("SELECT COUNT(*) FROM cr_event"),
        "since": first, "days": (now - first).days if first else 0,
    }

    # ---- reading done for the leads ----
    covers_read = one("SELECT COUNT(*) FROM cr_cover WHERE status IN ('ok', 'partial')")
    reading = {
        "covers": covers_read,
        "covers_tried": one("SELECT COUNT(*) FROM cr_cover"),
        "changes": one("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr_changes WHERE status='ok')"),
        "changed_words": one("SELECT SUM(inserted_words + deleted_words) FROM cr_changes WHERE status='ok'"),
        "discussions": one("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr_discussion "
                           "WHERE status <> 'no recorded discussion')"),
        "meetings": one("SELECT COUNT(*) FROM cr_meeting"),
        "ai": one("SELECT COUNT(*) FROM cr_ai WHERE status='ok'"),
        "minutes": minutes,
        "hours_saved": round(covers_read * minutes / 60, 1),
    }

    # ---- routing ----
    routed = one("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr_route)")
    moved = one("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr_override WHERE field='owner')")
    # counted per CR (not per revision), like `routed`
    by_source = dict(db.execute("SELECT source, COUNT(*) FROM (SELECT DISTINCT spec, cr_no, source FROM cr_route) "
                                "GROUP BY source").fetchall())
    routing = {
        "routed": routed, "reassigned": moved,
        "right_first": round(100 * (routed - moved) / routed) if routed else None,
        "by_rule": by_source.get("rule", 0), "by_ai": by_source.get("ai-suggested", 0),
        "fallback": by_source.get("fallback", 0),
        "prefiltered": one("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr_route WHERE prefiltered=1)"),
    }

    # ---- decisions ----
    items = collect(store, owners) if owners else []
    open_items = [i for i in items if i.to_decide]
    seen = {(r["spec"], r["cr_no"], r["rev"]): _t(r["first_seen"])
            for r in db.execute("SELECT spec, cr_no, rev, first_seen FROM cr")}
    rows = db.execute("SELECT spec, cr_no, rev, decision, decided_at FROM cr_decision ORDER BY id").fetchall()
    days = []
    for r in rows:
        s, d = seen.get((r["spec"], r["cr_no"], r["rev"])), _t(r["decided_at"])
        if s and d and d >= s:
            days.append((d - s).total_seconds() / 86400)
    waiting = [i for i in open_items if (seen.get(i.key) and (now - seen[i.key]).days > 7)]
    week0 = _monday(now)
    per_week = []
    for w in range(WEEKS - 1, -1, -1):
        start = week0 - timedelta(weeks=w)
        n = sum(1 for r in rows if (t := _t(r["decided_at"])) and start <= t < start + timedelta(weeks=1))
        per_week.append((start.strftime("%d %b"), n))
    kinds = dict.fromkeys(dec.DECISIONS, 0)
    for i in items:
        if i.state["status"] == "decided" and i.state["decision"]:
            kinds[i.state["decision"]["decision"]] = kinds.get(i.state["decision"]["decision"], 0) + 1
    decisions = {
        "total": len(rows), "open": len(open_items), "waiting": len(waiting),
        "high_open": sum(1 for i in open_items if i.level == "High"),
        "median_days": round(statistics.median(days), 1) if days else None,
        "per_week": _bars(per_week), "kinds": _bars(list(kinds.items())),
    }

    # ---- changes found per weekly run ----
    per_run = []
    for r in runs[-WEEKS:]:
        n = one("SELECT COUNT(*) FROM cr_event WHERE run_id=?", r["run_id"])
        per_run.append((f"#{r['run_id']} · {(_t(r['started_at']) or now).strftime('%d %b')}", n))

    return {"coverage": coverage, "reading": reading, "routing": routing, "decisions": decisions,
            "runs": _bars(per_run), "now": now}
