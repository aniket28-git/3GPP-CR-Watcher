"""Web UI tests with Flask's test client (no real server, no network)."""

import re
import shutil

import pytest
import yaml

from cr_watcher.config import load_config
from cr_watcher.web.app import create_app

from conftest import FIXTURES, WEEK2

HOST = {"base_url": "http://127.0.0.1:8765"}


@pytest.fixture
def setup(tmp_path, cfg):
    """App in demo mode (offline sources only) with a config file in a temp folder."""
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump({
        "specs": cfg.specs, "min_release": 18, "max_release": 21, "categories_first": ["F", "B", "C"],
        "db_path": str(cfg.db_path), "cache_dir": str(cfg.cache_dir), "output_dir": str(cfg.output_dir),
        "request_delay_s": 0}), encoding="utf-8")
    cfg = load_config(cfg_file)
    app = create_app(cfg, cfg_file, offline_sources=[("week 1", FIXTURES), ("week 2", WEEK2)], allow_live=False)
    app.testing = True
    client = app.test_client()
    return app, client, cfg_file


def csrf(client):
    html = client.get("/", **HOST).get_data(as_text=True)
    return re.search(r'csrf: "([^"]+)"', html).group(1)


def run_job(app, client, kind, source):
    r = client.post("/api/run", data={"kind": kind, "source": source, "csrf_token": csrf(client)}, **HOST)
    assert r.status_code == 202
    app.extensions["crw"]["jobs"].wait()
    job = client.get("/api/job", **HOST).get_json()
    assert job["state"] == "done", job
    return job


def test_empty_dashboard_offers_baseline(setup):
    _, client, _ = setup
    html = client.get("/", **HOST).get_data(as_text=True)
    assert "Create baseline" in html and "Demo mode" in html
    for page in ("/digests", "/crs", "/settings"):
        assert client.get(page, **HOST).status_code == 200


def test_full_flow_baseline_run_digest_search(setup):
    app, client, _ = setup
    job = run_job(app, client, "backfill", 0)
    assert job["result"]["specs_done"] == 9

    job = run_job(app, client, "run", 1)
    assert job["result"]["counts"] == {"new": 1, "revised": 1, "status_change": 2}
    run_id = job["result"]["run_id"]

    dash = client.get("/", **HOST).get_data(as_text=True)
    assert "Run now" in dash and "Latest changes" in dash and ">5951<" in dash

    digest = client.get(f"/digest/{run_id}", **HOST).get_data(as_text=True)
    assert "3GPP CR digest" in digest and "TSG: – → " in digest
    dl = client.get(f"/digest/{run_id}?download=1", **HOST)
    assert "attachment" in dl.headers["Content-Disposition"]

    hits = client.get("/crs?q=NTN-Config", **HOST).get_data(as_text=True)
    assert "Clarification on validity duration in NTN-Config" in hits and "2 revisions" in hits   # rev - and rev 1 of CR 5950
    only_b = client.get("/crs?spec=38.331&category=B", **HOST).get_data(as_text=True)
    assert ">5951<" in only_b and ">5950<" not in only_b

    detail = client.get("/cr/38.331/5947", **HOST).get_data(as_text=True)
    assert "R2-2609999" in detail and "new rev" in detail


def test_settings_save_and_validation(setup):
    app, client, cfg_file = setup
    token = csrf(client)
    bad = client.post("/settings", data={"specs": "38.331, hello", "min_release": "18", "max_release": "21",
                                         "csrf_token": token}, **HOST)
    assert "Not a spec number: hello" in bad.get_data(as_text=True)

    ok = client.post("/settings", data={"specs": "38.331 24.501", "min_release": "17", "max_release": "21",
                                        "categories_first": ["F", "B"], "proxy": "http://proxy.example:8080",
                                        "output_dir": "reports/", "request_delay_s": "2", "cache_ttl_hours": "12",
                                        "csrf_token": token}, follow_redirects=True, **HOST)
    page = ok.get_data(as_text=True)
    assert "Settings saved." in page and "Rebuild baseline" in page
    saved = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert saved["specs"] == ["38.331", "24.501"] and saved["min_release"] == 17
    assert saved["proxy"] == "http://proxy.example:8080"
    assert "db_path" in saved                              # keys not on the form are kept
    assert app.extensions["crw"]["cfg"].specs == ["38.331", "24.501"]   # live config reloaded


def test_post_without_token_is_refused(setup):
    _, client, _ = setup
    assert client.post("/api/run", data={"kind": "run", "source": 0}, **HOST).status_code == 403
    assert client.post("/settings", data={"specs": "38.331"}, **HOST).status_code == 403


def test_foreign_host_header_is_refused(setup):
    _, client, _ = setup
    assert client.get("/", base_url="http://evil.example:8765").status_code == 403


def test_second_run_while_busy_is_rejected(setup, monkeypatch):
    app, client, _ = setup
    jobs = app.extensions["crw"]["jobs"]
    from cr_watcher.web.jobs import Job
    jobs.current = Job(kind="run", source="x")          # pretend a run is in progress
    r = client.post("/api/run", data={"kind": "run", "source": 0, "csrf_token": csrf(client)}, **HOST)
    assert r.status_code == 409


def test_unknown_cr_is_404(setup):
    _, client, _ = setup
    assert client.get("/cr/38.331/0000", **HOST).status_code == 404


# ---- Phase 12.10: the refreshed look ----

def test_sidebar_marks_the_current_page_and_every_page_has_a_header(setup):
    app, client, _ = setup
    for url, label in (("/", "Dashboard"), ("/crs", "Search CRs"), ("/settings", "Settings"), ("/outbox", "Outbox")):
        html = client.get(url, **HOST).get_data(as_text=True)
        assert '<aside class="side"' in html and '<header class="pagehead">' in html, url
        # exactly one nav link is current, and it is this page's
        assert html.count('aria-current="page"') == 1, url
        assert re.search(r'aria-current="page"[^>]*>.*?' + label, html, re.S), url
    assert "plex-sans-400.woff2" in client.get("/static/app.css", **HOST).get_data(as_text=True)


def test_settings_shows_status_tiles_and_grouped_sections(setup):
    app, client, _ = setup
    html = client.get("/settings", **HOST).get_data(as_text=True)
    for name in ("AI summaries", "Lead emails", "Routing", "Database"):
        assert f'<span class="tname">{name}</span>' in html
    assert "Preview files" in html                       # default mail mode: nothing is sent
    for anchor in ("watch", "downloads", "digest", "maintenance", "routing", "elsewhere"):
        assert f'href="#{anchor}"' in html and f'id="{anchor}"' in html
    for group in ("Read from 3GPP", "AI", "Routing and email", "Housekeeping"):
        assert f"<h3>{group}</h3>" in html
    assert 'name="specs"' in html and "settings.js" in html   # textarea still the real field


def test_saving_settings_keeps_a_backup_of_the_previous_file(setup):
    app, client, cfg_file = setup
    before = cfg_file.read_text(encoding="utf-8")
    client.post("/settings", data={"specs": "38.331", "min_release": "18", "max_release": "21",
                                   "csrf_token": csrf(client)}, **HOST)
    assert (cfg_file.parent / "config.yaml.bak").read_text(encoding="utf-8") == before


# ---- Phase 12.11: downloads through the UI ----

def test_tdoc_zip_and_word_download_through_the_ui(setup):
    app, client, cfg_file = setup
    z = client.get("/tdoc/R2-2509472/zip", **HOST)
    assert z.status_code == 200 and z.data[:2] == b"PK"
    assert 'filename="R2-2509472.zip"' in z.headers["Content-Disposition"]
    w = client.get("/tdoc/R2-2509472/word", **HOST)
    assert w.status_code == 200 and "attachment" in w.headers["Content-Disposition"]
    assert w.headers["Content-Disposition"].rstrip('"').lower().endswith((".docx", ".doc"))


def test_missing_tdoc_gives_a_clear_page_with_a_portal_link(setup):
    app, client, _ = setup
    r = client.get("/tdoc/R2-0000000/zip", **HOST)
    html = r.get_data(as_text=True)
    assert r.status_code == 502 and "could not be downloaded" in html and "Open R2-0000000 on the portal" in html
    assert client.get("/tdoc/..%2Fx/zip", **HOST).status_code == 404
    assert client.get("/tdoc/R2-2509472/exe", **HOST).status_code == 404


def test_download_icons_on_cr_page(setup):
    app, client, _ = setup
    run_job(app, client, "backfill", 0)
    html = client.get("/cr/38.323/0151", **HOST).get_data(as_text=True)
    assert '/tdoc/R2-2509472/word' in html and '/tdoc/R2-2509472/zip' in html and 'class="dl"' in html
    assert "[zip]" not in html


def test_digest_in_the_ui_downloads_zips_through_this_server(setup):
    app, client, _ = setup
    run_job(app, client, "backfill", 0)
    job = run_job(app, client, "run", 1)
    run_id = client.get("/digests", **HOST).get_data(as_text=True)
    rid = int(re.search(r"/digest/(\d+)", run_id).group(1))
    shown = client.get(f"/digest/{rid}", **HOST).get_data(as_text=True)
    saved = client.get(f"/digest/{rid}?download=1", **HOST).get_data(as_text=True)
    assert "DownloadTDoc.aspx" not in shown and "/tdoc/" in shown
    assert "DownloadTDoc.aspx" in saved            # the saved file still works on its own
