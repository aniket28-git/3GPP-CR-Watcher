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


TAG_FILTERS = {"gen": "generation", "layer": "layer", "feature": "feature"}  # URL arg -> cr_tag.kind


def tag_values(con: sqlite3.Connection, kind: str) -> list[str]:
    return [r[0] for r in con.execute("SELECT DISTINCT value FROM cr_tag WHERE kind=? ORDER BY value", (kind,))]


def tags_for(con: sqlite3.Connection, keys: list[tuple[str, str, str]]) -> dict:
    """{(spec, cr_no, rev): {"generation": [...], "layer": [...], "feature": [...]}} for these keys only."""
    out: dict = {}
    for spec, cr_no, rev in keys:
        for kind, value in con.execute(
                "SELECT kind, value FROM cr_tag WHERE spec=? AND cr_no=? AND rev=? ORDER BY kind, value",
                (spec, cr_no, rev)):
            out.setdefault((spec, cr_no, rev), {"generation": [], "layer": [], "feature": []})[kind].append(value)
    return out


def search_crs(con: sqlite3.Connection, f: dict, page: int) -> tuple[list[dict], int]:
    """Filter the cr table. Every user value goes in as a ? parameter (no SQL injection)."""
    where, params = [], []
    for col in ("spec", "release", "category", "wg_status", "tsg_status"):
        if f.get(col):
            where.append(f"{col} = ?")
            params.append(f[col])
    for arg, kind in TAG_FILTERS.items():
        if f.get(arg):
            where.append("EXISTS (SELECT 1 FROM cr_tag t WHERE t.spec = cr.spec AND t.cr_no = cr.cr_no "
                         "AND t.rev = cr.rev AND t.kind = ? AND t.value = ?)")
            params += [kind, f[arg]]
    # Phase 11: CRs with an event in a given run (the overview matrix links here)
    if str(f.get("run") or "").isdigit():
        where.append("EXISTS (SELECT 1 FROM cr_event e WHERE e.spec = cr.spec AND e.cr_no = cr.cr_no "
                     "AND e.rev = cr.rev AND e.run_id = ?)")
        params.append(int(f["run"]))
    # Phase 9 filters (owner as shown, incl. reassignments; pre-filtered and not restored)
    if f.get("owner"):
        where.append(f"EXISTS (SELECT 1 FROM cr_route rt WHERE rt.spec = cr.spec AND rt.cr_no = cr.cr_no "
                     f"AND rt.rev = cr.rev AND {EFFECTIVE_OWNER_SQL} = ?)")
        params.append(f["owner"])
    if f.get("prefiltered") in ("yes", "no"):
        cond = (f"EXISTS (SELECT 1 FROM cr_route rt WHERE rt.spec = cr.spec AND rt.cr_no = cr.cr_no "
                f"AND rt.rev = cr.rev AND rt.prefiltered = 1) AND NOT {RESTORED_SQL}")
        where.append(cond if f["prefiltered"] == "yes" else f"NOT ({cond})")
    # Phase 12.8: only CRs whose tracked text changes contain the words (keys found by changes.py)
    if f.get("change_keys") is not None:
        keys = ["|".join(k) for k in f["change_keys"]] or ["-none-"]
        where.append(f"(spec || '|' || cr_no || '|' || rev) IN ({','.join('?' for _ in keys)})")
        params += keys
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


def related_crs(con: sqlite3.Connection, latest: dict, no_bundle_pattern) -> list[dict]:
    """Other CRs with the same first work item and the same meeting (TSG, else WG): the bundle."""
    wi = (latest.get("wi") or "").split(",")[0].strip()
    meeting = latest.get("tsg_meeting") or latest.get("wg_meeting")
    if not wi or not meeting or no_bundle_pattern.search(wi):
        return []
    rows = con.execute(
        """SELECT * FROM cr WHERE (wi = ? OR wi LIKE ?) AND (tsg_meeting = ? OR (tsg_meeting = '' AND wg_meeting = ?))
           AND NOT (spec = ? AND cr_no = ?) ORDER BY spec, cr_no, rev""",
        (wi, wi + ",%", meeting, meeting, latest["spec"], latest["cr_no"])).fetchall()
    return [dict(r) for r in rows]


def cr_history(con: sqlite3.Connection, spec: str, cr_no: str) -> tuple[list[dict], list[dict]]:
    revs = [dict(r) for r in con.execute(
        "SELECT * FROM cr WHERE spec=? AND cr_no=? ORDER BY CASE WHEN rev='-' THEN 0 ELSE CAST(rev AS INTEGER) END",
        (spec, cr_no)).fetchall()]
    events = [dict(r) for r in con.execute(
        """SELECT e.*, r.started_at FROM cr_event e JOIN run r USING (run_id)
           WHERE e.spec=? AND e.cr_no=? ORDER BY e.id""", (spec, cr_no)).fetchall()]
    return revs, events


def covers_for(con: sqlite3.Connection, spec: str, cr_no: str) -> dict:
    """{rev: cover dict} for every revision of one CR that has a cr_cover row (Phase 7)."""
    from cr_watcher.report import cover_view
    rows = con.execute("SELECT * FROM cr_cover WHERE spec=? AND cr_no=?", (spec, cr_no)).fetchall()
    return {r["rev"]: cover_view(r) for r in rows}


def ai_for(con: sqlite3.Connection, spec: str, cr_no: str) -> dict:
    """{rev: effective AI view (overrides applied)} for one CR (Phase 8)."""
    from cr_watcher.summarize import effective
    ai = {r["rev"]: r for r in con.execute("SELECT * FROM cr_ai WHERE spec=? AND cr_no=?", (spec, cr_no))}
    ov: dict = {}
    for r in con.execute("SELECT * FROM cr_override WHERE spec=? AND cr_no=? ORDER BY id", (spec, cr_no)):
        ov.setdefault(r["rev"], []).append(r)
    return {rev: effective(ai.get(rev), ov.get(rev, [])) for rev in set(ai) | set(ov)}


# Owner as shown: the newest lead reassignment of this CR (any revision), else the rule result.
EFFECTIVE_OWNER_SQL = ("COALESCE((SELECT o.new FROM cr_override o WHERE o.spec = cr.spec AND o.cr_no = cr.cr_no "
                       "AND o.field = 'owner' ORDER BY o.id DESC LIMIT 1), rt.owner)")
RESTORED_SQL = ("EXISTS (SELECT 1 FROM cr_override o WHERE o.spec = cr.spec AND o.cr_no = cr.cr_no "
                "AND o.field = 'prefilter' AND o.new = 'restored')")


def route_for(con: sqlite3.Connection, spec: str, cr_no: str, owners) -> dict:
    """{rev: effective route view} for one CR (Phase 9)."""
    from cr_watcher.routing import effective_route
    ov = con.execute("SELECT * FROM cr_override WHERE spec=? AND cr_no=? ORDER BY id", (spec, cr_no)).fetchall()
    return {r["rev"]: effective_route(r, ov, owners)
            for r in con.execute("SELECT * FROM cr_route WHERE spec=? AND cr_no=?", (spec, cr_no))}


def route_owners(con: sqlite3.Connection) -> list[str]:
    return [r[0] for r in con.execute(
        f"SELECT DISTINCT {EFFECTIVE_OWNER_SQL} FROM cr JOIN cr_route rt USING (spec, cr_no, rev) ORDER BY 1")]
