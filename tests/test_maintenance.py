"""Phase 12.1: maintenance steps as buttons on the Settings page (no network, no LLM)."""

import re

import pytest
import yaml

from cr_watcher.config import load_config
from cr_watcher.web.app import create_app
from cr_watcher.web.jobs import Job
from cr_watcher.web.maintenance import TASKS, read_params

from conftest import FIXTURES, WEEK2

HOST = {"base_url": "http://127.0.0.1:8765"}


@pytest.fixture
def setup(tmp_path, cfg, monkeypatch):
    """Demo-mode app (offline sources only), config in a temp folder, no LLM key."""
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "COMPANY_LLM_KEY"):
        monkeypatch.delenv(var, raising=False)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump({
        "specs": cfg.specs, "min_release": 18, "max_release": 21, "categories_first": ["F", "B", "C"],
        "db_path": str(cfg.db_path), "cache_dir": str(cfg.cache_dir), "output_dir": str(cfg.output_dir),
        "request_delay_s": 0}), encoding="utf-8")
    cfg = load_config(cfg_file)
    app = create_app(cfg, cfg_file, offline_sources=[("week 1", FIXTURES), ("week 2", WEEK2)], allow_live=False)
    app.testing = True
    return app, app.test_client()


def csrf(client):
    html = client.get("/", **HOST).get_data(as_text=True)
    return re.search(r'csrf: "([^"]+)"', html).group(1)


def start(app, client, kind, **params):
    data = {"kind": kind, "source": 0, "csrf_token": csrf(client), **params}
    r = client.post("/api/run", data=data, **HOST)
    assert r.status_code == 202, r.get_data(as_text=True)
    app.extensions["crw"]["jobs"].wait()
    return client.get("/api/job", **HOST).get_json()


def baseline(app, client):
    job = start(app, client, "backfill")
    assert job["state"] == "done", job


def test_settings_page_lists_every_step(setup):
    _, client = setup
    html = client.get("/settings", **HOST).get_data(as_text=True)
    assert 'id="maintenance"' in html and 'id="jobbox"' in html
    for t in TASKS.values():
        assert f'data-kind="{t.key}"' in html and t.label in html
    assert 'data-param="no_ai"' in html and 'data-param="retry"' in html and 'data-param="limit"' in html


def test_read_params_clamps_and_defaults():
    covers = TASKS["covers"]
    assert read_params(covers, {}) == {"limit": 50, "retry": False}
    assert read_params(covers, {"limit": "99999", "retry": "1"}) == {"limit": 500, "retry": True}
    assert read_params(covers, {"limit": "abc"})["limit"] == 50
    assert read_params(covers, {"limit": "-5"})["limit"] == 1
    assert read_params(TASKS["discussions"], {"no_ai": "1"}) == {"limit": 30, "no_ai": True}
    assert read_params(TASKS["retag"], {"limit": "7", "no_ai": "1"}) == {}   # options a step lacks are ignored


def test_retag_runs_as_a_job(setup):
    app, client = setup
    baseline(app, client)
    job = start(app, client, "retag")
    assert job["state"] == "done" and job["label"] == "Re-tag all CRs" and job["unit"] == "items"
    assert job["result"]["task"] is True and job["result"]["summary"].startswith("Re-tagged")
    assert job["result"]["errors"] == [] and job["message"] == "Finished"


def test_covers_step_reads_saved_cover_sheets(setup):
    app, client = setup
    baseline(app, client)
    job = start(app, client, "covers", limit="3")
    assert job["state"] == "done", job
    assert job["result"]["summary"].startswith("Cover sheets:")
    assert job["total"] >= 1                        # progress counted items


def test_ai_step_without_key_reports_off(setup):
    app, client = setup
    baseline(app, client)
    job = start(app, client, "summarize", limit="5")
    assert job["state"] == "done"
    assert job["result"]["off"]                      # e.g. "no API key"
    assert job["message"] == "Finished with problems"


def test_discussions_no_ai_never_asks_the_llm(setup, monkeypatch):
    app, client = setup
    baseline(app, client)
    import cr_watcher.service as service
    monkeypatch.setattr(service, "make_client", lambda cfg: pytest.fail("LLM asked despite 'no AI'"))
    job = start(app, client, "discussions", limit="3", no_ai="1")
    assert job["state"] == "done", job
    assert job["result"]["summary"].startswith("Discussions:")


def test_unknown_step_missing_token_and_busy(setup):
    app, client = setup
    token = csrf(client)
    assert client.post("/api/run", data={"kind": "rm-rf", "source": 0, "csrf_token": token}, **HOST).status_code == 400
    assert client.post("/api/run", data={"kind": "covers", "source": 0}, **HOST).status_code == 403
    app.extensions["crw"]["jobs"].current = Job(kind="covers", source="x")    # pretend one is running
    r = client.post("/api/run", data={"kind": "retag", "source": 0, "csrf_token": token}, **HOST)
    assert r.status_code == 409
