"""Phase 12.6: the impact page - counted from the database, empty-safe."""

from datetime import datetime, timedelta, timezone

import pytest
import yaml

from cr_watcher.config import load_config
from cr_watcher.fetch import Fetcher
from cr_watcher.impact import compute
from cr_watcher.routing import load_owners
from cr_watcher.service import backfill, covers, make_downloader, route_stored
from cr_watcher.store import Store
from cr_watcher.web.app import create_app

from conftest import FIXTURES

HOST = {"base_url": "http://127.0.0.1:8765"}


def test_empty_database_gives_zeros_not_errors(cfg):
    with Store(cfg.db_path) as st:
        m = compute(st, cfg, None)
    assert m["coverage"]["revisions"] == 0 and m["routing"]["right_first"] is None
    assert m["decisions"]["median_days"] is None and len(m["decisions"]["per_week"]) == 8


@pytest.fixture
def filled(cfg):
    backfill(cfg, Fetcher(cfg, offline_dir=FIXTURES), cfg.specs)
    covers(cfg, make_downloader(cfg, Fetcher(cfg, offline_dir=FIXTURES)), limit=50)
    route_stored(cfg, use_ai=False, limit=500)
    return cfg


def test_counts_per_cr_and_decision_timing(filled):
    cfg = filled
    owners = load_owners(cfg.owners_file)
    with Store(cfg.db_path) as st:
        routed = st.db.execute("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr_route)").fetchone()[0]
        key = ("38.323", "0151", "1")
        seen = datetime.fromisoformat(st.db.execute("SELECT first_seen FROM cr WHERE spec=? AND cr_no=? AND rev=?",
                                                    key).fetchone()[0])
        st.add_decision(key, "Monitor", "", "", "Aniket", "web")
        st.db.execute("UPDATE cr_decision SET decided_at=?", ((seen + timedelta(days=3)).isoformat(),))
        st.add_override(("38.322", "0071", "1"), "owner", "l2", "nas", "Aniket", "")   # one reassignment
        st.db.commit()
        m = compute(st, cfg, owners, minutes=15, now=seen + timedelta(days=4))
    r, ro, d = m["reading"], m["routing"], m["decisions"]
    assert r["covers"] == 2 and r["hours_saved"] == 0.5 and r["changes"] == 1      # 2 cover sheets x 15 min
    assert ro["routed"] == routed and ro["reassigned"] == 1
    assert ro["right_first"] == round(100 * (routed - 1) / routed)
    assert ro["by_rule"] + ro["by_ai"] + ro["fallback"] >= routed - 1                # per CR, not per revision
    assert d["total"] == 1 and d["median_days"] == 3.0 and d["per_week"][-1]["n"] == 1
    assert {b["label"]: b["n"] for b in d["kinds"]}["Monitor"] == 1


def test_impact_page_renders_and_clamps_minutes(filled, tmp_path):
    cfg = filled
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump({"specs": cfg.specs, "db_path": str(cfg.db_path),
                                        "cache_dir": str(cfg.cache_dir), "output_dir": str(cfg.output_dir),
                                        "owners_file": str(cfg.owners_file), "product_file": str(cfg.product_file)}))
    app = create_app(load_config(cfg_file), cfg_file, offline_sources=[("w", FIXTURES)], allow_live=False)
    c = app.test_client()
    html = c.get("/impact?minutes=9999", **HOST).get_data(as_text=True)
    assert "Work the tool does instead of a person" in html and 'value="240"' in html
    assert "No decisions yet" in html and 'href="/impact"' in html
    assert c.get("/impact?minutes=abc", **HOST).status_code == 200
