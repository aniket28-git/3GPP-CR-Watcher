"""Phase 11 tests: overview matrix, narrative validation and caching, overview in page/digest/email."""

import json
import re

import pytest

from cr_watcher import narrative as nv
from cr_watcher import routing as rt
from cr_watcher import summarize as sm
from cr_watcher.diff import Event
from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.report import write_digest
from cr_watcher.store import Store
from cr_watcher.tags import TagRules

HOST = {"base_url": "http://127.0.0.1:8765"}


def ai(level, layer="RRC"):
    impact = {x: sm.LayerImpact("None", "-") for x in sm.UE_LAYERS}
    if level:
        impact[layer] = sm.LayerImpact(level, "why")
    return sm.AiResult(summary=f"Summary of a {level} change.", impact=impact, action="Monitor", effort="S",
                       confidence="High")


# (spec, cr_no, title, AI level or None, layer the AI rates, tsg_meeting)
SYNTH = [
    ("38.331", "5618", "NTN eventD2 correction", "High", "RRC", "RAN#114"),
    ("38.331", "5620", "RRC field description fix", "Low", "RRC", "RAN#114"),
    ("38.321", "0151", "MAC timer fix", "Medium", "MAC", "RAN#114"),
    ("36.331", "5100", "EN-DC band combination fix", None, "RRC", "RAN#113"),   # LTE + multi-RAT, no AI
    ("24.501", "7060", "5GMM cause handling", "High", "NAS", "CT#114"),
]


def synthetic_run(cfg, rows=SYNTH):
    recs = []
    for spec, no, title, _, _, mtg in rows:
        v = {k: "" for k in RECORD_FIELDS}
        v.update(spec=spec, cr_no=no, rev="-", category="F", release="Rel-19", title=title,
                 tsg_meeting=mtg, tsg_status="approved")
        recs.append(CrRecord(**v))
    with Store(cfg.db_path) as st:
        st.upsert(recs)
        st.replace_rule_tags(recs, TagRules({}))
        for (spec, no, _, lvl, layer, _), r in zip(rows, recs):
            if lvl:
                st.save_ai(r.key, "ok", ai(lvl, layer), model="fake", prompt_version="t", input_hash="h")
        run_id = st.start_run("run")
        st.add_events(run_id, [Event(*r.key, "new") for r in recs])
        st.finish_run(run_id, sorted({r.spec for r in recs}), [])
        rt.route_all(st, cfg, [r.key for r in recs])
    return run_id


# ---- matrix -------------------------------------------------------------------------------

def test_matrix_counts(cfg):
    run_id = synthetic_run(cfg)
    with Store(cfg.db_path) as st:
        m = nv.matrix(st, run_id)
    rows = {r["gen"]: r for r in m["rows"]}
    assert [r["gen"] for r in m["rows"]] == ["NR", "LTE", "multi-RAT", "3G", "2G", "6G"]
    assert rows["NR"]["cells"]["RRC"] == {"n": 2, "high": 1}          # 5618 High, 5620 Low
    assert rows["NR"]["cells"]["MAC"] == {"n": 1, "high": 0}
    assert rows["NR"]["cells"]["NAS"] == {"n": 1, "high": 1}          # 24.501 is NR
    assert (rows["NR"]["total"], rows["NR"]["high"]) == (4, 2)
    assert rows["LTE"]["total"] == 1 and rows["LTE"]["cells"]["RRC"]["n"] == 1
    assert rows["multi-RAT"]["total"] == 1                            # EN-DC counts in both rows
    assert rows["6G"]["total"] == 0 and m["six_g_text"].startswith("No CRs yet")


def test_plenary_and_headline(cfg):
    run_id = synthetic_run(cfg)
    with Store(cfg.db_path) as st:
        ov = nv.overview(st, cfg, run_id)
    h = ov["headline"]
    assert h["plenary"] == "RAN#114, CT#114"
    assert (h["changes"], h["crs"], h["high"], h["rated"]) == (5, 5, 2, 4)
    assert h["prefiltered"] == 1                                       # 5620: AI all Low/None


# ---- narrative ----------------------------------------------------------------------------

def test_validation_drops_unknown_and_uncited():
    allowed = {"38.331 CR 5618", "38.321 CR 0151"}
    answer = json.dumps({"bullets": [
        {"text": "NTN measurement fix for eventD2.", "crs": ["38.331 CR 5618"]},
        {"text": "MAC timer handling in 38.321 CR 151 changes.", "crs": []},       # ref in the text, unpadded
        {"text": "A new paging feature.", "crs": ["38.304 CR 0999"]},             # not in this run
        {"text": "General maintenance this week.", "crs": []},                     # no CR at all
    ]})
    kept, dropped = nv.validate(answer, allowed)
    assert [b["crs"] for b in kept] == [["38.331 CR 5618"], ["38.321 CR 0151"]]
    assert len(dropped) == 2 and "38.304 CR 0999" in dropped[0] and "cites no CR" in dropped[1]
    with pytest.raises(ValueError):
        nv.validate("no json here", allowed)


class FakeLlm:
    model = "fake"

    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer

    def complete(self, system, messages):
        self.calls.append(messages[0]["content"])
        refs = re.findall(r"^- (\d{2}\.\d{3} CR \d+)", messages[0]["content"], re.M)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer or json.dumps({"bullets": [
            {"text": f"Changes in {', '.join(refs)}.", "crs": refs},
            {"text": "Invented item.", "crs": ["99.999 CR 1"]}]})


def test_empty_generations_omitted_and_only_ai_crs_sent(cfg):
    run_id = synthetic_run(cfg)
    llm = FakeLlm()
    with Store(cfg.db_path) as st:
        stats = nv.build_narratives(st, cfg, run_id, llm)
        ov = nv.overview(st, cfg, run_id)
    assert len(llm.calls) == 1                     # only NR has AI-summarised CRs (LTE CR has no AI)
    assert "36.331 CR 5100" not in llm.calls[0] and "38.331 CR 5618" in llm.calls[0]
    assert (stats.built, stats.dropped) == (1, 1)
    assert [n["gen"] for n in ov["narrative"]] == ["NR"]
    b = ov["narrative"][0]["bullets"][0]
    assert ("38.331 CR 5618", "38.331", "5618") in b["links"]


def test_narrative_cached_per_run_and_prompt_version(cfg, monkeypatch):
    run_id = synthetic_run(cfg)
    llm = FakeLlm()
    with Store(cfg.db_path) as st:
        nv.build_narratives(st, cfg, run_id, llm)
        assert nv.build_narratives(st, cfg, run_id, llm).cached == 1
        monkeypatch.setattr(nv, "PROMPT_VERSION", "p-test")
        assert nv.build_narratives(st, cfg, run_id, llm).built == 1
    assert len(llm.calls) == 2


def test_failures_and_no_client(cfg):
    run_id = synthetic_run(cfg)
    with Store(cfg.db_path) as st:
        assert "no LLM client" in nv.build_narratives(st, cfg, run_id, None).summary_line
        s = nv.build_narratives(st, cfg, run_id, FakeLlm(json.dumps({"bullets": [{"text": "x", "crs": ["1.234 CR 5"]}]})))
        assert s.failed and "no valid bullet" in s.failed[0]
        s = nv.build_narratives(st, cfg, run_id, FakeLlm(sm.http_error(400, "credit balance is too low")))
        assert len(s.failed) == 1
        assert nv.overview(st, cfg, run_id)["narrative"] == []


# ---- overview everywhere -------------------------------------------------------------------------

def test_overview_in_digest_page_and_owner_email(cfg):
    from cr_watcher.notify import notify_run
    from cr_watcher.web.app import create_app
    from conftest import FIXTURES
    cfg.mail = {"owner_email": "owner@example.com"}
    run_id = synthetic_run(cfg)
    with Store(cfg.db_path) as st:
        nv.build_narratives(st, cfg, run_id, FakeLlm())
        html = write_digest(st, cfg, run_id).read_text(encoding="utf-8")
        notify_run(st, cfg, run_id, nv.run_keys(st, run_id))
    assert "This week: 5 CR changes" in html and "after RAN#114, CT#114" in html
    assert "/crs?run=1&amp;gen=NR&amp;layer=RRC" in html and "AI summary · from this week" in html
    owner = next((cfg.outbox_dir / "run1").glob("*owner*.html")).read_text(encoding="utf-8")
    assert "This week: 5 CR changes" in owner and "Decision progress per team" in owner
    app = create_app(cfg, None, offline_sources=[("w1", FIXTURES)], allow_live=False)
    app.testing = True
    c = app.test_client()
    page = c.get("/overview", **HOST).get_data(as_text=True)
    assert "5G NR" in page and "No CRs yet" in page and "NR this week" in page
    lst = c.get("/crs?run=1&gen=NR&layer=RRC", **HOST).get_data(as_text=True)
    assert "NTN eventD2 correction" in lst and "MAC timer fix" not in lst
