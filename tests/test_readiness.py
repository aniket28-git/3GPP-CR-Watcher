"""Phase 12.9: release readiness - CRs planned per SW release, done / open / overdue / dropped."""

from dataclasses import replace
from datetime import date

import pytest
import yaml

from cr_watcher.config import load_config
from cr_watcher.fetch import Fetcher
from cr_watcher.readiness import NO_RELEASE, compute
from cr_watcher.routing import load_owners
from cr_watcher.service import backfill, covers, make_downloader, route_stored
from cr_watcher.store import Store
from cr_watcher.web.app import create_app

from conftest import FIXTURES

A, B, C, D = ("38.321", "2227", "-"), ("38.321", "2226", "-"), ("38.321", "2224", "-"), ("38.321", "2223", "-")
APPROVED = ("38.323", "0151", "1")       # approved at RAN#110 in the fixture pages


@pytest.fixture
def planned(cfg):
    backfill(cfg, Fetcher(cfg, offline_dir=FIXTURES), cfg.specs)
    covers(cfg, make_downloader(cfg, Fetcher(cfg, offline_dir=FIXTURES)), limit=50)
    route_stored(cfg, use_ai=False, limit=500)
    with Store(cfg.db_path) as st:
        st.add_decision(A, "Needs implementation", "R25.1", "", "Aniket", "web")
        st.add_decision(B, "Needs implementation", "R25.1", "", "Aniket", "web")
        st.add_decision(B, "Already implemented", "CL 123456", "", "Aniket", "web")
        st.add_decision(C, "Needs implementation", "R25.2", "", "Aniket", "web")
        st.add_decision(C, "Not applicable", "dropped by product", "", "Aniket", "web")
        st.add_decision(D, "Needs implementation", "", "", "Aniket", "web")
    return replace(cfg, sw_releases={"R25.2": "2027-06-30", "R25.1": "2027-03-31"})


def rows(rel):
    return {r["item"].key: r for r in rel["rows"]}


def test_groups_statuses_and_order(planned):
    cfg = planned
    with Store(cfg.db_path) as st:
        r = compute(st, cfg, load_owners(cfg.owners_file), today=date(2027, 1, 15))
    names = [x["name"] for x in r["releases"]]
    assert names == ["R25.2", "R25.1", NO_RELEASE]                   # config order first, unnamed last
    r251 = next(x for x in r["releases"] if x["name"] == "R25.1")
    assert rows(r251)[A]["status"] == "open" and rows(r251)[B]["status"] == "done"
    assert r251["pct"] == 50 and r251["counts"] == {"open": 1, "done": 1, "dropped": 0} and not r251["late"]
    assert rows(next(x for x in r["releases"] if x["name"] == "R25.2"))[C]["status"] == "dropped"
    assert D in rows(r["releases"][-1])
    assert r["totals"] == {"planned": 4, "open": 2, "overdue": 0}


def test_overdue_after_the_due_date(planned):
    cfg = planned
    with Store(cfg.db_path) as st:
        r = compute(st, cfg, load_owners(cfg.owners_file), today=date(2027, 4, 1))
    r251 = next(x for x in r["releases"] if x["name"] == "R25.1")
    assert r251["late"] and r251["overdue"] == 1 and rows(r251)[A]["overdue"] and not rows(r251)[B]["overdue"]
    assert r["totals"]["overdue"] == 1


def test_approved_but_undecided_gap(planned):
    cfg = planned
    with Store(cfg.db_path) as st:
        gap = {it.key for it in compute(st, cfg, load_owners(cfg.owners_file))["gap"]}
        assert APPROVED in gap
        st.add_decision(APPROVED, "Monitor", "", "", "Aniket", "web")
        assert APPROVED not in {it.key for it in compute(st, cfg, load_owners(cfg.owners_file))["gap"]}


def test_page_and_config(planned, tmp_path):
    cfg = planned
    f = tmp_path / "c.yaml"
    f.write_text(yaml.safe_dump({"specs": cfg.specs, "db_path": str(cfg.db_path), "cache_dir": str(cfg.cache_dir),
                                 "output_dir": str(cfg.output_dir), "owners_file": str(cfg.owners_file),
                                 "product_file": str(cfg.product_file)}) + "sw_releases:\n  R25.1: 2020-01-31\n")
    loaded = load_config(f)
    assert loaded.sw_releases == {"R25.1": "2020-01-31"}                 # YAML date -> text
    c = create_app(loaded, f, offline_sources=[("w", FIXTURES)], allow_live=False).test_client()
    html = c.get("/releases", **{"base_url": "http://127.0.0.1:8765"}).get_data(as_text=True)
    assert "Release readiness" in html and "R25.1" in html and "past due date" in html
    assert "Mark implemented" in html and "Approved at plenary, not decided yet" in html and "code: CL 123456" in html
