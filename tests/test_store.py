"""End-to-end M2 test through the CLI and SQLite: backfill week 1, run week 2.

"Done when: a second run on changed fixtures logs exactly the expected events."
"""

import sqlite3

from cr_watcher import main as cli
from cr_watcher.store import Store

from conftest import FIXTURES, WEEK2

EXPECTED = {
    ("38.331", "5950", "1", "status_change", "tsg", "", "approved"),
    ("38.331", "5947", "4", "revised", None, None, None),
    ("38.331", "5951", "-", "new", None, None, None),
    ("24.501", "7296", "1", "status_change", "wg", "postponed", "agreed"),
}


def run_cli(monkeypatch, cfg, *args):
    # Make the CLI use our temp-folder Config instead of reading config.yaml.
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    return cli.main(list(args))


def events_in_db(db_path, run_id):
    con = sqlite3.connect(db_path)
    rows = con.execute(
        "SELECT spec, cr_no, rev, event, field, old_status, new_status FROM cr_event WHERE run_id=?",
        (run_id,)).fetchall()
    con.close()
    return set(rows)


def test_backfill_then_run(monkeypatch, cfg):
    assert run_cli(monkeypatch, cfg, "--offline", str(FIXTURES), "backfill") == 0
    with Store(cfg.db_path) as st:
        assert st.count() == 50                 # 50 rows across the 9 fixtures
        assert st.db.execute("SELECT COUNT(*) FROM cr_event").fetchone()[0] == 0

    assert run_cli(monkeypatch, cfg, "--offline", str(WEEK2), "run") == 0
    with Store(cfg.db_path) as st:
        run_id = st.latest_run_id("run")
        assert events_in_db(cfg.db_path, run_id) == EXPECTED
        # state updated: 50 + 2 new rows (5947 rev 4, 5951); removed row 7282 is kept
        assert st.count() == 52
        r = st.load_spec("38.331")[("38.331", "5950", "1")]
        assert (r.tsg_status, r.to_ver) == ("approved", "18.12.0")

    # Running week 2 again changes nothing
    assert run_cli(monkeypatch, cfg, "--offline", str(WEEK2), "run") == 0
    with Store(cfg.db_path) as st:
        assert events_in_db(cfg.db_path, st.latest_run_id("run")) == set()


def test_first_run_without_backfill_is_a_baseline(monkeypatch, cfg):
    assert run_cli(monkeypatch, cfg, "--offline", str(FIXTURES), "run", "--no-digest") == 0
    with Store(cfg.db_path) as st:
        assert st.count() == 50
        assert st.db.execute("SELECT COUNT(*) FROM cr_event").fetchone()[0] == 0


def test_failed_spec_is_reported_not_fatal(monkeypatch, cfg, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    code = run_cli(monkeypatch, cfg, "--offline", str(empty), "run", "--no-digest")
    assert code == 2
    with Store(cfg.db_path) as st:
        run = st.get_run(st.latest_run_id("run"))
        assert run["errors"].count("\n") == 8   # 9 specs failed, one line each
