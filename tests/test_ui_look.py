"""Phase 12.3: friendlier look - checks that the new pieces are on the pages."""

import re

import pytest
import yaml

from cr_watcher.config import load_config
from cr_watcher.web.app import create_app
from cr_watcher.fetch import Fetcher
from cr_watcher.service import covers, make_downloader, route_stored

from conftest import FIXTURES, WEEK2

HOST = {"base_url": "http://127.0.0.1:8765"}


@pytest.fixture
def client(tmp_path, cfg):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump({
        "specs": cfg.specs, "db_path": str(cfg.db_path), "cache_dir": str(cfg.cache_dir),
        "output_dir": str(cfg.output_dir), "request_delay_s": 0,
        "owners_file": str(cfg.owners_file), "product_file": str(cfg.product_file)}), encoding="utf-8")
    cfg = load_config(cfg_file)
    app = create_app(cfg, cfg_file, offline_sources=[("week 1", FIXTURES), ("week 2", WEEK2)], allow_live=False)
    app.testing = True
    c = app.test_client()
    token = re.search(r'csrf: "([^"]+)"', c.get("/", **HOST).get_data(as_text=True)).group(1)
    c.post("/api/run", data={"kind": "backfill", "source": 0, "csrf_token": token}, **HOST)
    app.extensions["crw"]["jobs"].wait()
    covers(cfg, make_downloader(cfg, Fetcher(cfg, offline_dir=FIXTURES)), limit=50)   # routing needs cover sheets
    route_stored(cfg, use_ai=False, limit=500)
    return c


def test_open_items_table_is_in_the_page_not_the_title(client):
    html = client.get("/", **HOST).get_data(as_text=True)
    title = re.search(r"<title>(.*?)</title>", html, re.S).group(1)
    assert "Open items" not in title                 # it used to be hidden inside <title>
    body = html.split("<main>", 1)[1]
    assert 'id="teams"' in body and "Open items per team" in body


def test_cr_page_has_facts_and_section_menu(client):
    html = client.get("/cr/38.331/5947", **HOST).get_data(as_text=True)
    assert 'class="facts"' in html and "To decide" in html
    for section in ("cover", "changes", "ai", "discussion", "decision", "routing", "revisions", "related", "history"):
        assert f'href="#{section}"' in html and f'id="{section}"' in html


def test_name_is_remembered_on_every_page(client):
    for page in ("/", "/cr/38.331/5947", "/settings"):
        assert "crw-name" in client.get(page, **HOST).get_data(as_text=True)


def test_cr_page_shows_tracked_changes(client):
    html = client.get("/cr/38.323/0151", **HOST).get_data(as_text=True)
    assert "What changes in the spec" in html
    assert '<ins class="d-ins">' in html and '<del class="d-del">' in html and "3.1 Definitions" in html
