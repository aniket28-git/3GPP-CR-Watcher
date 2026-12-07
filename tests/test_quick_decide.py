"""Phase 12.5: deciding straight from a queue row (POST /queue/<module>/decide, JSON answer)."""

import re

import pytest
import yaml

from cr_watcher.config import load_config
from cr_watcher.fetch import Fetcher
from cr_watcher.service import covers, make_downloader, route_stored
from cr_watcher.store import Store
from cr_watcher.web.app import create_app

from conftest import FIXTURES

HOST = {"base_url": "http://127.0.0.1:8765"}


@pytest.fixture
def env(tmp_path, cfg):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump({
        "specs": cfg.specs, "db_path": str(cfg.db_path), "cache_dir": str(cfg.cache_dir),
        "output_dir": str(cfg.output_dir), "request_delay_s": 0,
        "owners_file": str(cfg.owners_file), "product_file": str(cfg.product_file)}), encoding="utf-8")
    cfg = load_config(cfg_file)
    app = create_app(cfg, cfg_file, offline_sources=[("week 1", FIXTURES)], allow_live=False)
    app.testing = True
    c = app.test_client()
    token = re.search(r'csrf: "([^"]+)"', c.get("/", **HOST).get_data(as_text=True)).group(1)
    c.post("/api/run", data={"kind": "backfill", "source": 0, "csrf_token": token}, **HOST)
    app.extensions["crw"]["jobs"].wait()
    covers(cfg, make_downloader(cfg, Fetcher(cfg, offline_dir=FIXTURES)), limit=50)
    route_stored(cfg, use_ai=False, limit=500)
    return c, token, cfg


def post(c, token, module="l2", **data):
    r = c.post(f"/queue/{module}/decide", data={"csrf_token": token, **data}, **HOST)
    return r.status_code, r.get_json()


def test_queue_rows_have_quick_buttons_and_key_help(env):
    c, _, _ = env
    html = c.get("/queue/l2", **HOST).get_data(as_text=True)
    assert 'class="qrow" data-key="38.323|0151|1"' in html
    for label in ("Implemented", "Needs impl.", "N/A", "Monitor"):
        assert f">{label}</button>" in html
    assert "queue.js" in html and "<kbd>J</kbd>" in html


def test_decide_saves_one_decision(env):
    c, token, cfg = env
    code, data = post(c, token, key="38.323|0151|1", decision="Not applicable", who="Aniket")
    assert code == 200 and data["ok"] and data["decision"] == "Not applicable"
    with Store(cfg.db_path) as st:
        row = st.db.execute("SELECT * FROM cr_decision").fetchone()
    assert (row["spec"], row["cr_no"], row["rev"], row["decided_by"], row["channel"]) == ("38.323", "0151", "1", "Aniket", "web")
    html = c.get("/queue/l2", **HOST).get_data(as_text=True)
    assert 'data-key="38.323|0151|1"' not in html          # no longer in "To decide"


def test_decide_refuses_bad_input(env):
    c, token, _ = env
    assert post(c, token, key="38.323|0151|1", decision="Monitor", who="")[0] == 400               # no name
    assert post(c, token, key="38.323|0151|1", decision="Maybe", who="A")[0] == 400                # unknown decision
    assert post(c, token, key="38.323|0151|1", decision="Monitor", detail="soon", who="A")[0] == 400  # bad date
    assert post(c, token, key="24.501|7296|1", decision="Monitor", who="A")[0] == 404              # not in this queue
    assert post(c, token, module="nobody", key="38.323|0151|1", decision="Monitor", who="A")[0] == 404
    r = c.post("/queue/l2/decide", data={"key": "38.323|0151|1", "decision": "Monitor", "who": "A"}, **HOST)
    assert r.status_code == 403                                                                   # no CSRF token
