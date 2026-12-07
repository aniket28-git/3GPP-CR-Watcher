"""SQLite storage: current CR state, change events and run log.

Tables follow the plan's data model; columns added during the build are
marked "(added)". sqlite3 ships with Python, so there is no server to run:
the whole database is the single file data/cr.db.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from cr_watcher.diff import Event
from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.tags import TagRules

SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
    run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,                 -- (added)
    kind          TEXT NOT NULL,        -- (added) 'backfill' or 'run'
    specs_fetched TEXT,                 -- comma-separated
    errors        TEXT                  -- one line per failed spec
);

CREATE TABLE IF NOT EXISTS cr (
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    category TEXT, release TEXT, from_ver TEXT, to_ver TEXT, title TEXT,
    wg_doc TEXT, wg_status TEXT,        -- wg_status (added)
    wg_meeting TEXT, wg_source TEXT,    -- (added)
    tsg_doc TEXT, tsg_status TEXT,
    tsg_meeting TEXT, tsg_source TEXT,  -- (added)
    wi TEXT, remarks TEXT,              -- remarks (added)
    portal_cr_id TEXT,                  -- (added) for the CR-details link
    cover_date TEXT,                    -- not on the portal list; filled from the cover sheet in M4
    first_seen TEXT, last_seen TEXT,
    PRIMARY KEY (spec, cr_no, rev)
);

CREATE TABLE IF NOT EXISTS cr_event (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     INTEGER NOT NULL REFERENCES run(run_id),
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    event      TEXT NOT NULL CHECK (event IN ('new', 'revised', 'status_change')),
    field      TEXT,                    -- (added) 'wg' or 'tsg' for status_change
    old_status TEXT,
    new_status TEXT
);
CREATE INDEX IF NOT EXISTS ix_event_run ON cr_event(run_id);

-- Phase 6: generation / layer / feature tags. source = 'rule' (re-computed every
-- run), later 'ai' or 'manual' (never overwritten by the rules).
CREATE TABLE IF NOT EXISTS cr_tag (
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('generation', 'layer', 'feature')),
    value TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'rule',
    PRIMARY KEY (spec, cr_no, rev, kind, value)
);
CREATE INDEX IF NOT EXISTS ix_tag_value ON cr_tag(kind, value);

-- Phase 7: facts from the CR cover sheet in the WG TDoc (cr_watcher/enrich.py).
-- status: 'ok' | 'partial' | 'not available' | 'error'; error says why.
-- other_specs is JSON: [{"kind": "Other core specifications", "affected": true,
--                        "refs": "TS/TR 38.306 CR 1397"}, ...]  (read by Phase 9 routing)
CREATE TABLE IF NOT EXISTS cr_cover (
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    wg_doc TEXT,                        -- the TDoc the cover sheet was read from
    reason TEXT, summary TEXT, consequences TEXT, clauses TEXT,
    other_specs TEXT, impact_analysis TEXT, cover_date TEXT,
    source_file TEXT,                   -- Word file name inside the zip
    status TEXT NOT NULL, error TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (spec, cr_no, rev)
);

-- Phase 12.4: the exact text changes of a CR, from the tracked changes in its Word file
-- (cr_watcher/changes.py). status: 'ok' | 'no tracked changes' | 'error'.
-- json: {"paragraphs": [{"clause": "5.3.5.3 ...", "segments": [["same"|"ins"|"del", text], ...],
--                        "in_table": false}, ...], "more": N}
CREATE TABLE IF NOT EXISTS cr_changes (
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    wg_doc TEXT, json TEXT, inserted_words INTEGER, deleted_words INTEGER,
    status TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL,
    PRIMARY KEY (spec, cr_no, rev)
);

-- Phase 8: AI summary + impact per UE layer (cr_watcher/summarize.py). One row per CR
-- revision; input_hash changes when the prompt, profile or cover sheet changes.
-- status 'ok' or 'AI unavailable' (error says why; retried on the next run).
CREATE TABLE IF NOT EXISTS cr_ai (
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    summary TEXT, impact_json TEXT,      -- {"PHY": {"rating": "None", "reason": "..."}, ...}
    action TEXT, effort TEXT, confidence TEXT,
    model TEXT, prompt_version TEXT, input_hash TEXT,
    status TEXT NOT NULL, error TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (spec, cr_no, rev)
);

-- Phase 8: corrections by a lead. Never touched by runs; the newest one per field wins.
-- field: 'impact.PHY' ... 'impact.NAS', 'action', 'effort'
CREATE TABLE IF NOT EXISTS cr_override (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    field TEXT NOT NULL, old TEXT, new TEXT NOT NULL, comment TEXT,
    who TEXT NOT NULL, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_override_key ON cr_override(spec, cr_no, rev);

-- Phase 9: automatic routing result (cr_watcher/routing.py), recomputed every run.
-- A lead's reassignment / restore lives in cr_override (field 'owner' / 'prefilter')
-- and is applied on top when shown, so it survives every re-route.
CREATE TABLE IF NOT EXISTS cr_route (
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    owner TEXT NOT NULL, notify TEXT,     -- notify: JSON list of module keys
    rule_id TEXT, source TEXT NOT NULL,   -- rule | ai-suggested | fallback
    prefiltered INTEGER NOT NULL DEFAULT 0, reason TEXT,
    owners_digest TEXT,                   -- which owners.yaml version produced it
    updated_at TEXT NOT NULL,
    PRIMARY KEY (spec, cr_no, rev)
);

-- Phase 10: a lead's decision per CR revision (newest row wins). channel: web | email | reply
CREATE TABLE IF NOT EXISTS cr_decision (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    decision TEXT NOT NULL, detail TEXT, comment TEXT,
    decided_by TEXT NOT NULL, decided_at TEXT NOT NULL, channel TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_decision_cr ON cr_decision(spec, cr_no);

-- Phase 10: every email built (preview file or sent). kind: weekly | high | reminder | owner
-- keys: JSON list of [spec, cr_no, rev] the email is about (for the timeline and reminders)
CREATE TABLE IF NOT EXISTS cr_mail (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER, kind TEXT NOT NULL, module TEXT, to_addr TEXT, cc TEXT,
    subject TEXT, keys TEXT, path TEXT, mode TEXT NOT NULL, created_at TEXT NOT NULL
);

-- Phase 10: decision-link tokens already used (single use). Only a hash is stored.
CREATE TABLE IF NOT EXISTS cr_token_used (
    token_hash TEXT PRIMARY KEY, used_at TEXT NOT NULL
);

-- Phase 11: AI narrative per run and generation (cr_watcher/narrative.py).
-- bullets: JSON [{"text": "...", "crs": ["38.331 CR 5618", ...]}]; only bullets citing
-- CRs of that run are kept. Cached by input_hash (+ prompt_version).
CREATE TABLE IF NOT EXISTS cr_narrative (
    run_id INTEGER NOT NULL, generation TEXT NOT NULL,
    bullets TEXT, model TEXT, prompt_version TEXT, input_hash TEXT,
    status TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, generation)
);

-- Phase 12: a WG meeting's FTP folder and the documents picked from it (re-listed every few days)
CREATE TABLE IF NOT EXISTS cr_meeting (
    meeting TEXT PRIMARY KEY, folder TEXT, listed_at TEXT, files TEXT
);

-- Phase 12: discussion of a CR (newest revision). sources = the passages (id, source, url, text)
-- given to the LLM; json = the validated summary (every claim names a passage id);
-- chain = exact revision history. status: ok | no recorded discussion | passages only | AI unavailable
CREATE TABLE IF NOT EXISTS cr_discussion (
    spec TEXT NOT NULL, cr_no TEXT NOT NULL, rev TEXT NOT NULL,
    json TEXT, sources TEXT, chain TEXT, model TEXT, prompt_version TEXT, input_hash TEXT,
    status TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL,
    PRIMARY KEY (spec, cr_no, rev)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row  # rows behave like dicts: row["title"]
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # Context-manager protocol: lets callers write `with Store(path) as st:`
    # and the DB is closed automatically at the end of the block.
    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- runs ---------------------------------------------------------------
    def start_run(self, kind: str) -> int:
        cur = self.db.execute("INSERT INTO run (started_at, kind) VALUES (?, ?)", (now_iso(), kind))
        self.db.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, specs: list[str], errors: list[str]) -> None:
        self.db.execute(
            "UPDATE run SET finished_at=?, specs_fetched=?, errors=? WHERE run_id=?",
            (now_iso(), ",".join(specs), "\n".join(errors) or None, run_id),
        )
        self.db.commit()

    def get_run(self, run_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM run WHERE run_id=?", (run_id,)).fetchone()

    def latest_run_id(self, kind: str = "run") -> int | None:
        row = self.db.execute(
            "SELECT MAX(run_id) AS r FROM run WHERE kind=? AND finished_at IS NOT NULL", (kind,)
        ).fetchone()
        return row["r"]

    def previous_run(self, run_id: int) -> sqlite3.Row | None:
        """The finished run (any kind) just before run_id - the digest's 'since' date."""
        return self.db.execute(
            "SELECT * FROM run WHERE run_id < ? AND finished_at IS NOT NULL ORDER BY run_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()

    # ---- CR state -----------------------------------------------------------
    def load_spec(self, spec: str) -> dict[tuple[str, str, str], CrRecord]:
        """Everything we know about one spec, keyed by (spec, cr_no, rev)."""
        cols = ", ".join(RECORD_FIELDS)
        rows = self.db.execute(f"SELECT {cols} FROM cr WHERE spec=?", (spec,)).fetchall()
        # Dict comprehension: {key_expr: value_expr for item in iterable}
        recs = [CrRecord(**{k: (r[k] or "") for k in RECORD_FIELDS}) for r in rows]
        return {rec.key: rec for rec in recs}

    def upsert(self, records: list[CrRecord]) -> None:
        """Insert new rows, update existing ones; keeps first_seen on updates."""
        ts = now_iso()
        cols = ", ".join(RECORD_FIELDS)
        marks = ", ".join("?" for _ in RECORD_FIELDS)
        updates = ", ".join(f"{c}=excluded.{c}" for c in RECORD_FIELDS if c not in ("spec", "cr_no", "rev"))
        sql = (
            f"INSERT INTO cr ({cols}, first_seen, last_seen) VALUES ({marks}, ?, ?) "
            f"ON CONFLICT(spec, cr_no, rev) DO UPDATE SET {updates}, last_seen=excluded.last_seen"
        )
        # getattr(obj, "name") reads a field by its name given as a string.
        self.db.executemany(sql, [tuple(getattr(r, c) for c in RECORD_FIELDS) + (ts, ts) for r in records])
        self.db.commit()

    def delete_keys(self, keys: list[tuple[str, str, str]]) -> None:
        self.db.executemany("DELETE FROM cr WHERE spec=? AND cr_no=? AND rev=?", keys)
        self.db.executemany("DELETE FROM cr_tag WHERE spec=? AND cr_no=? AND rev=?", keys)
        self.db.executemany("DELETE FROM cr_cover WHERE spec=? AND cr_no=? AND rev=?", keys)
        self.db.commit()

    # ---- tags (Phase 6) -------------------------------------------------------
    def replace_rule_tags(self, records: list[CrRecord], rules: TagRules) -> int:
        """Recompute rule tags for these records; 'ai'/'manual' tags are kept. Returns tags written."""
        keys = [r.key for r in records]
        self.db.executemany("DELETE FROM cr_tag WHERE spec=? AND cr_no=? AND rev=? AND source='rule'", keys)
        rows = [(r.spec, r.cr_no, r.rev, t.kind, t.value, t.source) for r in records for t in rules.tag(r)]
        self.db.executemany("INSERT OR IGNORE INTO cr_tag (spec, cr_no, rev, kind, value, source) "
                            "VALUES (?, ?, ?, ?, ?, ?)", rows)
        self.db.commit()
        return len(rows)

    def specs_in_db(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT spec FROM cr ORDER BY spec")]

    def tags_by_key(self, keys: list[tuple[str, str, str]] | None = None) -> dict:
        """{(spec, cr_no, rev): {"generation": [...], "layer": [...], "feature": [...]}}"""
        rows = self.db.execute("SELECT spec, cr_no, rev, kind, value FROM cr_tag").fetchall()
        wanted = set(keys) if keys is not None else None
        out: dict = {}
        for spec, cr_no, rev, kind, value in rows:
            key = (spec, cr_no, rev)
            if wanted is not None and key not in wanted:
                continue
            out.setdefault(key, {"generation": [], "layer": [], "feature": []})[kind].append(value)
        return out

    def count(self, spec: str | None = None) -> int:
        if spec:
            return self.db.execute("SELECT COUNT(*) FROM cr WHERE spec=?", (spec,)).fetchone()[0]
        return self.db.execute("SELECT COUNT(*) FROM cr").fetchone()[0]

    # ---- cover sheets (Phase 7) ----------------------------------------------
    def crs_by_key(self, keys: list[tuple[str, str, str]]) -> dict:
        """{key: cr row} for the given keys (one query per key; fine for a weekly run)."""
        out = {}
        for k in keys:
            row = self.db.execute("SELECT * FROM cr WHERE spec=? AND cr_no=? AND rev=?", k).fetchone()
            if row is not None:
                out[k] = row
        return out

    def covers_by_key(self, keys: list[tuple[str, str, str]] | None = None) -> dict:
        """{key: cr_cover row}; all rows when keys is None."""
        rows = self.db.execute("SELECT * FROM cr_cover").fetchall()
        wanted = set(keys) if keys is not None else None
        return {(r["spec"], r["cr_no"], r["rev"]): r for r in rows
                if wanted is None or (r["spec"], r["cr_no"], r["rev"]) in wanted}

    def save_cover(self, key: tuple[str, str, str], wg_doc: str, status: str,
                   cover=None, error: str | None = None) -> None:
        """Insert or replace the cover-sheet row of one CR revision.

        cover is an enrich.CoverSheet (or None when the sheet could not be read).
        Also copies the cover date into cr.cover_date, the column kept for it since M1.
        """
        c = cover
        self.db.execute(
            """INSERT OR REPLACE INTO cr_cover (spec, cr_no, rev, wg_doc, reason, summary, consequences,
                   clauses, other_specs, impact_analysis, cover_date, source_file, status, error, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, wg_doc,
             c.reason if c else None, c.summary if c else None, c.consequences if c else None,
             c.clauses if c else None, c.other_specs_json() if c else None,
             c.impact_analysis if c else None, c.cover_date if c else None,
             c.source_file if c else None, status, error, now_iso()))
        if c and c.cover_date:
            self.db.execute("UPDATE cr SET cover_date=? WHERE spec=? AND cr_no=? AND rev=?", (c.cover_date, *key))
        self.db.commit()

    # ---- tracked changes (Phase 12.4) -------------------------------------------
    def save_changes(self, key: tuple[str, str, str], wg_doc: str, changes=None, error: str | None = None) -> None:
        """Store the text changes of one CR revision (changes is a changes.Changes, or None with an error)."""
        self.db.execute(
            """INSERT OR REPLACE INTO cr_changes (spec, cr_no, rev, wg_doc, json, inserted_words, deleted_words,
                   status, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, wg_doc, changes.to_json() if changes else None,
             changes.inserted_words if changes else 0, changes.deleted_words if changes else 0,
             changes.status if changes else "error", error, now_iso()))
        self.db.commit()

    def changes_keys(self) -> set:
        return {tuple(r) for r in self.db.execute("SELECT spec, cr_no, rev FROM cr_changes")}

    # ---- AI summaries and overrides (Phase 8) ---------------------------------
    def ai_by_key(self, keys: list[tuple[str, str, str]] | None = None) -> dict:
        rows = self.db.execute("SELECT * FROM cr_ai").fetchall()
        wanted = set(keys) if keys is not None else None
        return {(r["spec"], r["cr_no"], r["rev"]): r for r in rows
                if wanted is None or (r["spec"], r["cr_no"], r["rev"]) in wanted}

    def save_ai(self, key: tuple[str, str, str], status: str, result=None, *, model: str = "",
                prompt_version: str = "", input_hash: str = "", error: str | None = None) -> None:
        """Insert or replace the AI row of one CR revision (result = summarize.AiResult or None)."""
        r = result
        self.db.execute(
            """INSERT OR REPLACE INTO cr_ai (spec, cr_no, rev, summary, impact_json, action, effort,
                   confidence, model, prompt_version, input_hash, status, error, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, r.summary if r else None, r.impact_json() if r else None, r.action if r else None,
             r.effort if r else None, r.confidence if r else None, model, prompt_version, input_hash,
             status, error, now_iso()))
        self.db.commit()

    def overrides_by_key(self, keys: list[tuple[str, str, str]] | None = None) -> dict:
        """{key: [override rows, oldest first]}"""
        out: dict = {}
        wanted = set(keys) if keys is not None else None
        for r in self.db.execute("SELECT * FROM cr_override ORDER BY id").fetchall():
            k = (r["spec"], r["cr_no"], r["rev"])
            if wanted is None or k in wanted:
                out.setdefault(k, []).append(r)
        return out

    def add_override(self, key: tuple[str, str, str], field: str, old: str, new: str,
                     who: str, comment: str = "") -> None:
        self.db.execute("INSERT INTO cr_override (spec, cr_no, rev, field, old, new, comment, who, at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (*key, field, old, new, comment, who, now_iso()))
        self.db.commit()

    # ---- routing (Phase 9) ----------------------------------------------------
    def routes_by_key(self, keys: list[tuple[str, str, str]] | None = None) -> dict:
        rows = self.db.execute("SELECT * FROM cr_route").fetchall()
        wanted = set(keys) if keys is not None else None
        return {(r["spec"], r["cr_no"], r["rev"]): r for r in rows
                if wanted is None or (r["spec"], r["cr_no"], r["rev"]) in wanted}

    def save_route(self, key: tuple[str, str, str], owner: str, notify: list[str], rule_id: str,
                   source: str, prefiltered: bool, reason: str, owners_digest: str) -> None:
        self.db.execute(
            """INSERT OR REPLACE INTO cr_route (spec, cr_no, rev, owner, notify, rule_id, source,
                   prefiltered, reason, owners_digest, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, owner, json.dumps(notify), rule_id, source, int(prefiltered), reason, owners_digest, now_iso()))
        self.db.commit()

    def cr_overrides(self, spec: str, cr_no: str) -> list:
        """All overrides of one CR, every revision, oldest first (routing carries them forward)."""
        return self.db.execute("SELECT * FROM cr_override WHERE spec=? AND cr_no=? ORDER BY id",
                               (spec, cr_no)).fetchall()

    # ---- decisions and mail (Phase 10) ---------------------------------------
    def add_decision(self, key: tuple[str, str, str], decision: str, detail: str, comment: str,
                     who: str, channel: str) -> None:
        self.db.execute("INSERT INTO cr_decision (spec, cr_no, rev, decision, detail, comment, decided_by, "
                        "decided_at, channel) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (*key, decision, detail, comment, who, now_iso(), channel))
        self.db.commit()

    def decisions_for(self, spec: str, cr_no: str) -> list:
        """All decisions of one CR (every revision), oldest first."""
        return self.db.execute("SELECT * FROM cr_decision WHERE spec=? AND cr_no=? ORDER BY id",
                               (spec, cr_no)).fetchall()

    def use_token(self, token_hash: str) -> bool:
        """Mark a decision-link token used. False if it was used before (single use)."""
        try:
            self.db.execute("INSERT INTO cr_token_used (token_hash, used_at) VALUES (?, ?)", (token_hash, now_iso()))
            self.db.commit()
            return True
        except sqlite3.IntegrityError:          # PRIMARY KEY already there
            return False

    def log_mail(self, run_id: int | None, kind: str, module: str | None, to_addr: str, cc: str,
                 subject: str, keys: list, path: str, mode: str) -> None:
        self.db.execute("INSERT INTO cr_mail (run_id, kind, module, to_addr, cc, subject, keys, path, mode, "
                        "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, kind, module, to_addr, cc, subject, json.dumps([list(k) for k in keys]),
                         path, mode, now_iso()))
        self.db.commit()

    def mails_for_cr(self, spec: str, cr_no: str) -> list:
        """Emails that mentioned this CR (any revision), oldest first."""
        like = f'%["{spec}", "{cr_no}", %'
        return self.db.execute("SELECT * FROM cr_mail WHERE keys LIKE ? ORDER BY id", (like,)).fetchall()

    # ---- events -------------------------------------------------------------
    def add_events(self, run_id: int, events: list[Event]) -> None:
        self.db.executemany(
            "INSERT INTO cr_event (run_id, spec, cr_no, rev, event, field, old_status, new_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(run_id, e.spec, e.cr_no, e.rev, e.event, e.field, e.old, e.new) for e in events],
        )
        self.db.commit()

    def events_for_run(self, run_id: int) -> list[sqlite3.Row]:
        """Events of one run joined with the CR row they refer to."""
        return self.db.execute(
            """SELECT e.event, e.field, e.old_status, e.new_status, c.*
               FROM cr_event e JOIN cr c
                 ON c.spec = e.spec AND c.cr_no = e.cr_no AND c.rev = e.rev
               WHERE e.run_id = ? ORDER BY e.id""",
            (run_id,),
        ).fetchall()
