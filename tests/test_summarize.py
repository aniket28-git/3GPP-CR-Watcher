"""Phase 8 tests: AI summary + impact per layer, with a fake LLM (no network, no key).

The cover sheets come from the real TDocs in tests/fixtures/coversheets (Phase 7).
"""

import json

import pytest

from cr_watcher import enrich as en
from cr_watcher import summarize as sm
from cr_watcher.diff import Event
from cr_watcher.report import write_digest
from cr_watcher.store import Store

from test_enrich import MapDownloader, store_with_crs   # reuse the Phase 7 helpers


def answer(rrc="High", nas="None", action="Needs implementation", **extra) -> str:
    """A valid model answer as JSON text."""
    impact = {layer: {"rating": "None", "reason": "not touched"} for layer in sm.UE_LAYERS}
    impact["RRC"] = {"rating": rrc, "reason": "new IE eventD2PhysCellId-r19 in ReportConfigNR"}
    impact["NAS"] = {"rating": nas, "reason": "-"}
    data = {"summary": "Lets the UE map several eventD2 reference locations. Adds a new IE and a capability.",
            "impact": impact, "suggested_action": action, "effort": "M", "confidence": "Medium"}
    data.update(extra)
    return json.dumps(data)


class FakeLlm:
    """Returns the queued answers in order; records every call."""
    model = "fake-model"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def complete(self, system, messages):
        self.calls.append((system, [dict(m) for m in messages]))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def with_covers(cfg, tdocs):
    keys = store_with_crs(cfg, tdocs)
    with Store(cfg.db_path) as st:
        en.enrich(st, cfg, keys, MapDownloader())
    return keys


def run_ai(cfg, keys, llm, **kw):
    with Store(cfg.db_path) as st:
        return sm.summarize(st, cfg, keys, llm, **kw)


def ai_row(cfg, key):
    with Store(cfg.db_path) as st:
        return st.ai_by_key([key]).get(key)


# ---- JSON validation ----------------------------------------------------------------------

def test_valid_answer():
    r = sm.validate(answer())
    assert r.impact["RRC"].rating == "High" and r.impact["PHY"].rating == "None"
    assert (r.action, r.effort, r.confidence) == ("Needs implementation", "M", "Medium")


def test_code_fence_and_case_are_tolerated():
    r = sm.validate("```json\n" + answer(rrc="medium", action="monitor") + "\n```")
    assert r.impact["RRC"].rating == "Medium" and r.action == "Monitor"


@pytest.mark.parametrize("bad, why", [
    ("Sorry, I cannot help.", "no JSON object"),
    ('{"summary": "x", "impact": }', "not valid JSON"),
    (answer(rrc="Huge"), "impact.RRC.rating"),
    (answer(action="Ship it"), "suggested_action"),
    (answer(effort="XL"), "effort"),
    (answer(summary=""), "summary is empty"),
])
def test_invalid_answers(bad, why):
    with pytest.raises(ValueError, match=why):
        sm.validate(bad)


def test_missing_layer():
    data = json.loads(answer())
    del data["impact"]["PDCP"]
    with pytest.raises(ValueError, match="impact.PDCP missing"):
        sm.validate(json.dumps(data))


# ---- retry, storage, failures ---------------------------------------------------------------

def test_bad_json_retried_once_then_ok(cfg):
    keys = with_covers(cfg, ["R2-2509476"])
    llm = FakeLlm("not json", answer())
    stats = run_ai(cfg, keys, llm)
    assert stats.done == 1 and len(llm.calls) == 2
    retry_msgs = llm.calls[1][1]
    assert retry_msgs[1]["role"] == "assistant" and "not valid" in retry_msgs[2]["content"]
    row = ai_row(cfg, keys[0])
    assert row["status"] == "ok" and json.loads(row["impact_json"])["RRC"]["rating"] == "High"
    assert row["model"] == "fake-model" and row["prompt_version"] == sm.PROMPT_VERSION


def test_bad_json_twice_gives_ai_unavailable(cfg):
    keys = with_covers(cfg, ["R2-2509476", "C1-257789"])
    llm = FakeLlm("nope", "still nope", answer())       # CR 1: 2 bad answers; CR 2: good
    stats = run_ai(cfg, keys, llm)
    assert len(stats.failed) == 1 and stats.done == 1
    assert ai_row(cfg, keys[0])["status"] == sm.UNAVAILABLE
    assert "no JSON object" in ai_row(cfg, keys[0])["error"]
    assert ai_row(cfg, keys[1])["status"] == "ok"


def test_llm_error_does_not_stop_the_run(cfg):
    keys = with_covers(cfg, ["R2-2509476", "C1-257789"])
    llm = FakeLlm(sm.LlmError("HTTP 529: overloaded"), answer())
    stats = run_ai(cfg, keys, llm)
    assert stats.done == 1 and "overloaded" in stats.failed[0]


# ---- caching ----------------------------------------------------------------------------------

def test_each_revision_summarised_once(cfg):
    keys = with_covers(cfg, ["R2-2509476"])
    llm = FakeLlm(answer())
    run_ai(cfg, keys, llm)
    again = run_ai(cfg, keys, llm)
    assert again.cached == 1 and again.done == 0 and len(llm.calls) == 1


def test_changed_cover_sheet_or_prompt_version_resummarises(cfg, monkeypatch):
    keys = with_covers(cfg, ["R2-2509476"])
    llm = FakeLlm(answer())
    run_ai(cfg, keys, llm)
    with Store(cfg.db_path) as st:                     # the cover sheet changes
        c = en.read_cover((en.Path(__file__).parent / "fixtures/coversheets/R2-2509476.zip").read_bytes())
        c.summary += "\nExtra sentence."
        st.save_cover(keys[0], "R2-2509476", "ok", cover=c)
    assert run_ai(cfg, keys, llm).done == 1
    monkeypatch.setattr(sm, "PROMPT_VERSION", "p-test")  # the prompt changes
    assert run_ai(cfg, keys, llm).done == 1
    assert len(llm.calls) == 3


def test_failed_ones_are_retried_next_run(cfg):
    keys = with_covers(cfg, ["R2-2509476"])
    run_ai(cfg, keys, FakeLlm(sm.LlmError("down")))
    assert run_ai(cfg, keys, FakeLlm(answer())).done == 1


# ---- nothing sent without a cover sheet -------------------------------------------------------

def test_nothing_sent_without_cover_sheet(cfg):
    keys = store_with_crs(cfg, ["R2-NONE", "R2-DOWN", "C1-266675"])   # no row / error / blank form
    with Store(cfg.db_path) as st:
        en.enrich(st, cfg, keys[1:], MapDownloader())
    llm = FakeLlm(answer())
    stats = run_ai(cfg, keys, llm)
    assert llm.calls == [] and stats.no_cover == 3 and stats.done == 0
    with Store(cfg.db_path) as st:
        assert st.ai_by_key() == {}


def test_prompt_has_cover_profile_rubric_and_tags(cfg):
    cfg.team_profile = "We build an NB-IoT NTN UE."
    keys = with_covers(cfg, ["R2-2509476"])
    llm = FakeLlm(answer())
    run_ai(cfg, keys, llm)
    system, msgs = llm.calls[0]
    user = msgs[0]["content"]
    assert "We build an NB-IoT NTN UE." in system and "New or changed mandatory UE behaviour" in system
    assert "TS 38.331" in user and "In the current eventD2 configuration" in user
    assert "Clauses affected: 5.5.4.15a, 6.3.2, 6.3.3" in user
    assert "Other core specifications: TS/TR 38.306 CR 1397" in user


# ---- overrides ----------------------------------------------------------------------------------

def test_override_wins_and_survives_next_run(cfg):
    keys = with_covers(cfg, ["R2-2509476"])
    run_ai(cfg, keys, FakeLlm(answer(rrc="High")))
    with Store(cfg.db_path) as st:
        st.add_override(keys[0], "impact.RRC", "High", "Low", "Priya", "only a field rename for us")
        st.add_override(keys[0], "action", "Needs implementation", "Monitor", "Priya")
    run_ai(cfg, keys, FakeLlm(answer(rrc="High")), force=True)     # AI asked again, says High again
    with Store(cfg.db_path) as st:
        view = sm.effective(st.ai_by_key()[keys[0]], st.overrides_by_key()[keys[0]])
    assert view["impact"]["RRC"]["rating"] == "Low"
    assert view["impact"]["RRC"]["overridden"]["who"] == "Priya"
    assert view["action"]["value"] == "Monitor"
    assert view["effort"]["value"] == "M" and view["effort"]["overridden"] is None
    assert ("RRC", "Low") in view["hot_layers"]


def test_newest_override_wins():
    rows = [{"id": 1, "field": "effort", "new": "L", "old": "M", "who": "a"},
            {"id": 2, "field": "effort", "new": "S", "old": "L", "who": "b"}]
    view = sm.effective(None, rows)
    assert view["effort"]["value"] == "S" and view["effort"]["overridden"]["who"] == "b"


# ---- clients --------------------------------------------------------------------------------

class Resp:
    def __init__(self, data, code=200):
        self.status_code, self._data, self.text = code, data, json.dumps(data)

    def json(self):
        return self._data


class Session:
    def __init__(self, resp):
        self.resp, self.sent = resp, None

    def post(self, url, headers=None, json=None, timeout=None):
        self.sent = (url, headers, json)
        return self.resp


def test_anthropic_request_and_reply():
    s = Session(Resp({"content": [{"type": "text", "text": "{...}"}]}))
    c = sm.AnthropicClient("claude-x", "KEY", session=s)
    assert c.complete("SYS", [{"role": "user", "content": "U"}]) == "{...}"
    url, headers, body = s.sent
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "KEY" and headers["anthropic-version"]
    assert body["system"] == "SYS" and body["model"] == "claude-x" and body["messages"][0]["content"] == "U"


def test_anthropic_http_error_is_llm_error():
    c = sm.AnthropicClient("m", "K", session=Session(Resp({"error": "bad key"}, 401)))
    with pytest.raises(sm.LlmError, match="HTTP 401"):
        c.complete("s", [])


def test_openai_compatible_request_and_reply():
    s = Session(Resp({"choices": [{"message": {"content": "hi"}}]}))
    c = sm.OpenAICompatibleClient("gw-model", "K", "https://gw.example/v1/chat/completions", session=s)
    assert c.complete("SYS", [{"role": "user", "content": "U"}]) == "hi"
    url, headers, body = s.sent
    assert headers["Authorization"] == "Bearer K"
    assert body["messages"][0] == {"role": "system", "content": "SYS"}


def test_make_client_from_config(cfg, monkeypatch):
    client, why = sm.make_client(cfg)
    assert client is None and "ANTHROPIC_API_KEY is not set" in why
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    client, _ = sm.make_client(cfg)
    assert isinstance(client, sm.AnthropicClient) and client.model == "claude-sonnet-5-5"
    cfg.llm = {"provider": "openai_compatible", "api_key_env": "MY_GW_KEY", "model": "m"}
    monkeypatch.setenv("MY_GW_KEY", "k")
    assert "endpoint must be set" in sm.make_client(cfg)[1]
    cfg.llm["endpoint"] = "https://gw.example/v1/chat/completions"
    assert isinstance(sm.make_client(cfg)[0], sm.OpenAICompatibleClient)
    cfg.llm["enabled"] = False
    assert "switched off" in sm.make_client(cfg)[1]


# ---- run level, digest, CLI, web --------------------------------------------------------------

def test_weekly_run_without_key_still_finishes(monkeypatch, cfg):
    from cr_watcher import main as cli
    from conftest import FIXTURES, WEEK2
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    cli.main(["--offline", str(FIXTURES), "backfill"])
    assert cli.main(["--offline", str(WEEK2), "run"]) == 0


def test_digest_shows_ai_with_label_and_overrides(cfg):
    keys = with_covers(cfg, ["R2-2509476", "C1-257789"])
    run_ai(cfg, keys, FakeLlm(answer(rrc="High")))
    with Store(cfg.db_path) as st:
        st.add_override(keys[0], "impact.RRC", "High", "Medium", "Priya")
        run_id = st.start_run("run")
        st.add_events(run_id, [Event(*k, "new") for k in keys])
        st.finish_run(run_id, ["38.331"], [])
        html = write_digest(st, cfg, run_id).read_text(encoding="utf-8")
    assert html.count("AI · check the CR") == 2
    assert "AI summaries for 2" in html
    assert 'class="imp Medium"' in html and "RRC Medium ✎" in html
    assert "Action: <strong>Needs implementation</strong>" in html


def test_summarize_command_needs_a_key(monkeypatch, cfg, capsys):
    from cr_watcher import main as cli
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    with_covers(cfg, ["R2-2509476"])
    assert cli.main(["summarize"]) == 1
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().out


def test_summarize_stored_picks_crs_with_covers(cfg):
    from cr_watcher.service import summarize_stored
    with_covers(cfg, ["R2-2509476", "R2-DOWN", "C1-257789"])
    llm = FakeLlm(answer())
    stats = summarize_stored(cfg, llm=llm, limit=10)
    assert stats.done == 2 and len(llm.calls) == 2
    assert summarize_stored(cfg, llm=llm, limit=10).done == 0     # nothing left to do


HOST = {"base_url": "http://127.0.0.1:8765"}


def test_web_override_flow(cfg):
    import re
    from cr_watcher.web.app import create_app
    keys = with_covers(cfg, ["R2-2509476"])
    run_ai(cfg, keys, FakeLlm(answer(rrc="High")))
    app = create_app(cfg, None, offline_sources=[], allow_live=False)
    app.testing = True
    c = app.test_client()
    page = c.get(f"/cr/38.331/{keys[0][1]}", **HOST).get_data(as_text=True)
    assert "AI · check the CR" in page and "eventD2PhysCellId-r19" in page
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    url = f"/cr/38.331/{keys[0][1]}/-/override"

    # no CSRF token -> refused; unknown field or missing name -> not saved
    assert c.post(url, data={"field": "impact.RRC", "new": "Low", "who": "x"}, **HOST).status_code == 403
    c.post(url, data={"csrf_token": token, "field": "impact.XYZ", "new": "Low", "who": "x"}, **HOST)
    c.post(url, data={"csrf_token": token, "field": "impact.RRC", "new": "Low", "who": ""}, **HOST)
    with Store(cfg.db_path) as st:
        assert st.overrides_by_key() == {}

    r = c.post(url, data={"csrf_token": token, "field": "impact.RRC", "new": "Low", "who": "Priya",
                          "comment": "rename only"}, **HOST, follow_redirects=True)
    page = r.get_data(as_text=True)
    assert "Saved: impact.RRC High → Low by Priya" in page
    assert "✎ Priya, was High" in page and 'value="Priya"' in page       # name remembered
    with Store(cfg.db_path) as st:
        o = st.overrides_by_key()[keys[0]][0]
    assert (o["field"], o["old"], o["new"], o["comment"]) == ("impact.RRC", "High", "Low", "rename only")


def test_account_problem_stops_after_first_cr(cfg):
    """Seen 3 Dec 2026: 'credit balance is too low' came back for every CR. Ask once, then stop."""
    keys = with_covers(cfg, ["R2-2509476", "C1-257789", "R1-2509715"])
    err = sm.http_error(400, '{"error":{"message":"Your credit balance is too low to access the Anthropic API."}}')
    assert err.account_level
    assert not sm.http_error(529, "overloaded").account_level and sm.http_error(401, "x").account_level
    llm = FakeLlm(err)
    stats = run_ai(cfg, keys, llm)
    assert len(llm.calls) == 1 and len(stats.failed) == 1
    assert "credit balance" in stats.summary_line
    with Store(cfg.db_path) as st:
        assert len(st.ai_by_key()) == 1          # the other two are simply asked next time
