"""Read-only SQL used by the web pages (the dashboard, digest history, search and CR detail pages)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

PAGE_SIZE = 100


def connect(db_path: Path) -> sqlite3.Connection:
    """A fresh connection per request: sqlite3 connections must stay in one thread."""
    from cr_watcher.store import SCHEMA
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=10)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)  # creates the tables on a brand-new database
    return con


def runs_with_counts(con: sqlite3.Connection, limit: int | None = None) -> list[dict]:
    sql = """
      SELECT r.*,
             SUM(e.event = 'new') AS n_new,
             SUM(e.event = 'revised') AS n_revised,
             SUM(e.event = 'status_change') AS n_status,
             COUNT(e.id) AS n_events
      FROM run r LEFT JOIN cr_event e ON e.run_id = r.run_id
      GROUP BY r.run_id ORDER BY r.run_id DESC"""
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [dict(r) for r in con.execute(sql).fetchall()]


def spec_overview(con: sqlite3.Connection, specs: list[str], run_id: int | None) -> list[dict]:
    """Per watched spec: stored rows, newest CR, and the change counts of one run."""
    rows = []
    for spec in specs:
        stored = con.execute("SELECT COUNT(*) FROM cr WHERE spec=?", (spec,)).fetchone()[0]
        approved = con.execute("SELECT COUNT(*) FROM cr WHERE spec=? AND tsg_status='approved'", (spec,)).fetchone()[0]
        counts = {"new": 0, "revised": 0, "status_change": 0}
        if run_id:
            for r in con.execute("SELECT event, COUNT(*) AS n FROM cr_event WHERE run_id=? AND spec=? GROUP BY event",
                                 (run_id, spec)):
                counts[r["event"]] = r["n"]
        rows.append({"spec": spec, "stored": stored, "approved": approved, **counts,
                     "changes": sum(counts.values())})
    return rows


def recent_events(con: sqlite3.Connection, run_id: int, limit: int = 12) -> list[dict]:
    return [dict(r) for r in con.execute(
        """SELECT e.event, e.field, e.old_status, e.new_status, c.spec, c.cr_no, c.rev, c.category,
                  c.release, c.title
           FROM cr_event e JOIN cr c USING (spec, cr_no, rev)
           WHERE e.run_id = ? ORDER BY e.id LIMIT ?""", (run_id, limit)).fetchall()]


def distinct(con: sqlite3.Connection, column: str) -> list[str]:
    # column comes from our own fixed list (never from the user), so the f-string is safe here
    return [r[0] for r in con.execute(
        f"SELECT DISTINCT {column} FROM cr WHERE {column} <> '' ORDER BY {column}").fetchall()]


def search_crs(con: sqlite3.Connection, f: dict, page: int) -> tuple[list[dict], int]:
    """Filter the cr table. Every user value goes in as a ? parameter (no SQL injection)."""
    where, params = [], []
    for col in ("spec", "release", "category", "wg_status", "tsg_status"):
        if f.get(col):
            where.append(f"{col} = ?")
            params.append(f[col])
    if f.get("q"):
        like = f"%{f['q']}%"
        where.append("(title LIKE ? OR wi LIKE ? OR wg_doc LIKE ? OR tsg_doc LIKE ? OR wg_source LIKE ? OR cr_no = ?)")
        params += [like, like, like, like, like, f["q"]]
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = con.execute(f"SELECT COUNT(*) FROM cr{clause}", params).fetchone()[0]
    rows = con.execute(
        f"""SELECT * FROM cr{clause}
            ORDER BY spec, CAST(cr_no AS INTEGER) DESC, rev DESC
            LIMIT {PAGE_SIZE} OFFSET {max(page - 1, 0) * PAGE_SIZE}""", params).fetchall()
    return [dict(r) for r in rows], total


def cr_history(con: sqlite3.Connection, spec: str, cr_no: str) -> tuple[list[dict], list[dict]]:
    revs = [dict(r) for r in con.execute(
        "SELECT * FROM cr WHERE spec=? AND cr_no=? ORDER BY CASE WHEN rev='-' THEN 0 ELSE CAST(rev AS INTEGER) END",
        (spec, cr_no)).fetchall()]
    events = [dict(r) for r in con.execute(
        """SELECT e.*, r.started_at FROM cr_event e JOIN run r USING (run_id)
           WHERE e.spec=? AND e.cr_no=? ORDER BY e.id""", (spec, cr_no)).fetchall()]
    return revs, events
