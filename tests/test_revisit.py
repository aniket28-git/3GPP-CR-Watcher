"""Phase 12.7: a Monitor decision comes back when its revisit date arrives."""

import json
from datetime import date, timedelta

import pytest

from cr_watcher import decisions as dec
from cr_watcher.fetch import Fetcher
from cr_watcher.notify import send_revisits
from cr_watcher.queue import collect
from cr_watcher.routing import load_owners
from cr_watcher.service import backfill, covers, make_downloader, route_stored
from cr_watcher.store import Store

from conftest import FIXTURES

KEY = ("38.323", "0151", "1")          # routed to the l2 module by the fixture owners.yaml


def row(rev, decision, detail="", n=0):
    return {"rev": rev, "decision": decision, "detail": detail, "decided_by": "A", "decided_at": f"2026-12-0{n + 1}"}


def test_state_revisit_only_for_monitor_with_a_date_that_has_come():
    today = date(2026, 12, 10)
    assert dec.state("1", [row("1", "Monitor", "2026-12-11")], today)["status"] == "decided"
    assert dec.state("1", [row("1", "Monitor", "2026-12-10")], today)["status"] == "revisit"
    assert dec.state("1", [row("1", "Monitor", "2026-11-01")], today)["status"] == "revisit"
    assert dec.state("1", [row("1", "Monitor")], today)["status"] == "decided"                  # no date
    assert dec.state("1", [row("1", "Not applicable", "")], today)["status"] == "decided"
    # a newer decision on the same revision replaces the Monitor
    later = [row("1", "Monitor", "2026-11-01"), row("1", "Not applicable", "", 1)]
    assert dec.state("1", later, today)["status"] == "decided"
    s = dec.state("1", [row("1", "Monitor", "2026-12-01")], today)
    assert s["decision"]["detail"] == "2026-12-01"                                               # kept for the page


@pytest.fixture
def routed(cfg):
    backfill(cfg, Fetcher(cfg, offline_dir=FIXTURES), cfg.specs)
    covers(cfg, make_downloader(cfg, Fetcher(cfg, offline_dir=FIXTURES)), limit=50)
    route_stored(cfg, use_ai=False, limit=500)
    return cfg


def monitor(cfg, when: date):
    with Store(cfg.db_path) as st:
        st.add_decision(KEY, "Monitor", when.isoformat(), "wait for RAN2#137", "Aniket", "web")


def test_due_monitor_is_back_in_the_queue(routed):
    cfg = routed
    owners = load_owners(cfg.owners_file)
    monitor(cfg, date.today() + timedelta(days=5))
    with Store(cfg.db_path) as st:
        it = next(i for i in collect(st, owners) if i.key == KEY)
    assert it.state["status"] == "decided" and not it.to_decide
    monitor(cfg, date.today())
    with Store(cfg.db_path) as st:
        it = next(i for i in collect(st, owners) if i.key == KEY)
    assert it.state["status"] == "revisit" and it.to_decide


def test_revisit_email_once_per_date(routed):
    cfg = routed
    monitor(cfg, date.today() - timedelta(days=1))
    with Store(cfg.db_path) as st:
        first = send_revisits(st, cfg)
        again = send_revisits(st, cfg)
        mails = st.db.execute("SELECT * FROM cr_mail WHERE kind='revisit'").fetchall()
    assert first.revisits == 1 and again.revisits == 0 and len(mails) == 1
    assert json.loads(mails[0]["keys"]) == [[*KEY, (date.today() - timedelta(days=1)).isoformat()]]
    assert "Revisit" in mails[0]["subject"] and mails[0]["to_addr"]
    html = open(mails[0]["path"], encoding="utf-8").read()
    assert "wait for RAN2#137" in html and "38.323 CR 0151" in html
    # the lead keeps monitoring with a new date that has also come -> mailed again for that date
    monitor(cfg, date.today())
    with Store(cfg.db_path) as st:
        assert send_revisits(st, cfg).revisits == 1


def test_nothing_due_nothing_sent(routed):
    cfg = routed
    monitor(cfg, date.today() + timedelta(days=30))
    with Store(cfg.db_path) as st:
        stats = send_revisits(st, cfg)
    assert stats.revisits == 0 and not stats.error and "0 revisit" in stats.summary_line


def test_pages_say_revisit_due(routed, tmp_path):
    import yaml
    from cr_watcher.config import load_config
    from cr_watcher.web.app import create_app
    cfg = routed
    monitor(cfg, date.today())
    f = tmp_path / "c.yaml"
    f.write_text(yaml.safe_dump({"specs": cfg.specs, "db_path": str(cfg.db_path), "cache_dir": str(cfg.cache_dir),
                                 "output_dir": str(cfg.output_dir), "owners_file": str(cfg.owners_file),
                                 "product_file": str(cfg.product_file)}))
    c = create_app(load_config(f), f, offline_sources=[("w", FIXTURES)], allow_live=False).test_client()
    host = {"base_url": "http://127.0.0.1:8765"}
    q = c.get("/queue/l2?chip=Revisit", **host).get_data(as_text=True)
    assert "Revisit due" in q and 'data-key="38.323|0151|1"' in q and "1 revisit due" in q
    page = c.get("/cr/38.323/0151", **host).get_data(as_text=True)
    assert "Revisit date reached" in page and "Revisit due – decide again" in page
