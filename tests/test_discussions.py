"""Phase 12 tests on real meeting documents saved by tools/spike_discussions.py (4 Dec 2026):

    tests/fixtures/discussions/RAN2_136/   chair notes, XR session notes, skeleton report v05,
                                           TDoc list (.xlsx, renamed: '#' -> '_')
    tests/fixtures/discussions/CT1_164/    draft meeting report v100 (.zip)
"""

import json

import pytest

from cr_watcher import discussions as ds
from cr_watcher import routing as rt
from cr_watcher import summarize as sm
from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.store import Store
from cr_watcher.tags import TagRules

from conftest import FIXTURES

DISC = FIXTURES / "discussions"
HOST = {"base_url": "http://127.0.0.1:8765"}


def source(cfg):
    return ds.MeetingSource(cfg, offline_dir=DISC)


def add_crs(cfg, rows):
    """rows: (spec, cr_no, rev, wg_doc, wg_meeting, title, source)"""
    recs = []
    for spec, no, rev, tdoc, mtg, title, src in rows:
        v = {k: "" for k in RECORD_FIELDS}
        v.update(spec=spec, cr_no=no, rev=rev, category="F", release="Rel-19", title=title, wg_doc=tdoc,
                 wg_meeting=mtg, wg_source=src, wg_status="agreed")
        recs.append(CrRecord(**v))
    with Store(cfg.db_path) as st:
        st.upsert(recs)
        st.replace_rule_tags(recs, TagRules({}))
    return [r.key for r in recs]


XR_DSR = ("38.331", "5928", "-", "R2-2608790", "RAN2#136", "Correction on DSR Reporting Threshold", "Ericsson")
RETX = [("38.322", "0077", "-", "R2-2606850", "RAN2#135", "Correction to RETX_COUNT accumulation", "vivo"),
        ("38.322", "0077", "1", "R2-2608332", "RAN2#136", "Correction to RETX_COUNT accumulation", "vivo, LG, Nokia")]
MPS = [("24.501", "7270", "-", "C1-266077", "CT1#164", "Correction for MPS in restricted area", "Peraton Labs"),
       ("24.501", "7270", "1", "C1-266607", "CT1#164", "Correction for MPS in restricted area", "Peraton Labs")]
UNKNOWN = ("38.331", "9999", "-", "R2-2699999", "RAN2#136", "Never discussed", "Nobody")


# ---- reading the real documents ------------------------------------------------------------------

def test_meeting_documents_and_tdoc_list(cfg):
    with Store(cfg.db_path) as st:
        m = source(cfg).meeting(st, "RAN2#136", "x")
    names = [d.name for d in m.docs]
    assert any("ChairNotes" in n for n in names) and any("Skeleton_Report_v05.docx" in n for n in names)
    assert m.tdoc_list["R2-2608332"]["Is revision of"] == "R2-2606850"
    assert not m.error


def test_passages_found_for_known_tdocs(cfg):
    with Store(cfg.db_path) as st:
        ran2 = source(cfg).meeting(st, "RAN2#136", "x")
        ct1 = source(cfg).meeting(st, "CT1#164", "x")
    ps = ds.find_passages({"R2-2608790"}, ran2.docs)
    assert ps and ps[0].id == "P1"
    text = "\n".join(p.text for p in ps)
    assert "Not pursued" in text and "Xiaomi think no change is needed" in text
    assert "| | " not in text                                        # empty table cells collapsed
    ps = ds.find_passages({"C1-266077", "C1-266607"}, ct1.docs)
    assert any("revised to C1-266607" in p.text for p in ps)
    assert len(ps) <= ds.MAX_PASSAGES
    assert ds.find_passages({"R2-2699999"}, ran2.docs) == []


def test_passage_stops_at_next_contribution():
    doc = ds.Doc("notes.docx", "", ["R2-2600001 | Fix A | Vendor A", "Agreed", "Vendor B supports",
                                    "R2-2600002 | Fix B | Vendor C", "Not pursued"])
    ps = ds.find_passages({"R2-2600001"}, [doc])
    assert ps[0].text == "R2-2600001 | Fix A | Vendor A\nAgreed\nVendor B supports"


# ---- validation ------------------------------------------------------------------------------------

def test_claims_without_valid_source_dropped():
    answer = json.dumps({
        "support": [{"who": ["Nokia"], "text": "agrees", "source": "P1"},
                    {"who": ["Acme"], "text": "invented", "source": "P9"}],
        "concerns": [{"who": ["Xiaomi"], "text": "no change needed", "resolved": "no", "source": "P1"},
                     {"who": ["X"], "text": "no source", "source": ""}],
        "changes": [{"text": "scope reduced", "source": "P7"}],
        "outcome": {"text": "Not pursued", "source": "P1"},
        "headline": {"text": "Concern from Xiaomi; not pursued", "sources": ["P1", "P5"]}})
    out, dropped = ds.validate(answer, {"P1", "P2"})
    assert [c["who"] for c in out["support"]] == [["Nokia"]]
    assert [c["who"] for c in out["concerns"]] == [["Xiaomi"]] and out["concerns"][0]["resolved"] == "no"
    assert out["changes"] == [] and out["outcome"]["text"] == "Not pursued"
    assert out["headline"] is None and dropped == 4
    with pytest.raises(ValueError):
        ds.validate("not json", {"P1"})


class FakeLlm:
    model = "fake"

    def __init__(self, answer=None):
        self.answer, self.calls = answer, []

    def complete(self, system, messages):
        self.calls.append(messages[0]["content"])
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer or json.dumps({
            "support": [{"who": ["Nokia", "Huawei"], "text": "parameter name already clear", "source": "P1"}],
            "concerns": [{"who": ["Xiaomi"], "text": "thinks no change is needed", "resolved": "no", "source": "P1"}],
            "changes": [], "outcome": {"text": "Not pursued", "source": "P1"},
            "headline": {"text": "Concern from Xiaomi; not pursued", "sources": ["P1"]}})


# ---- run level -----------------------------------------------------------------------------------

def stored(cfg, spec, no):
    with Store(cfg.db_path) as st:
        r = st.db.execute("SELECT * FROM cr_discussion WHERE spec=? AND cr_no=?", (spec, no)).fetchone()
    return ds.discussion_view(r)


def test_discuss_summarises_and_no_discussion_without_llm_call(cfg):
    keys = add_crs(cfg, [XR_DSR, UNKNOWN])
    llm = FakeLlm()
    with Store(cfg.db_path) as st:
        stats = ds.discuss(st, cfg, keys, source(cfg), llm)
    assert (stats.summarised, stats.no_discussion) == (1, 1) and len(llm.calls) == 1
    assert "[P1]" in llm.calls[0] and "R2-2608790" in llm.calls[0] and "R2-2699999" not in llm.calls[0]
    v = stored(cfg, "38.331", "5928")
    assert v["status"] == "ok" and v["summary"]["headline"]["text"] == "Concern from Xiaomi; not pursued"
    assert ds.headline(v) == "Concern from Xiaomi; not pursued"
    assert stored(cfg, "38.331", "9999")["status"] == ds.NO_DISCUSSION
    assert ds.headline(stored(cfg, "38.331", "9999")) == "No recorded discussion."


def test_revision_chain_across_meetings(cfg):
    keys = add_crs(cfg, RETX + MPS)
    with Store(cfg.db_path) as st:
        stats = ds.discuss(st, cfg, keys, source(cfg), None)
    assert stats.passages_only == 2                                 # one per CR (newest revision)
    v = stored(cfg, "38.322", "0077")
    assert [c["tdoc"] for c in v["chain"]] == ["R2-2606850", "R2-2608332"]
    assert v["chain"][1]["revision_of"] == "R2-2606850"
    assert any("Vivo clarifies" in p["text"] for p in v["passages"])
    assert stored(cfg, "24.501", "7270")["status"] == "passages only"


def test_passages_only_then_summarised_when_llm_arrives_and_cache(cfg):
    keys = add_crs(cfg, [XR_DSR])
    with Store(cfg.db_path) as st:
        ds.discuss(st, cfg, keys, source(cfg), None)
        assert ds.discuss(st, cfg, keys, source(cfg), None).cached == 1
        llm = FakeLlm()
        assert ds.discuss(st, cfg, keys, source(cfg), llm).summarised == 1
        assert ds.discuss(st, cfg, keys, source(cfg), llm).cached == 1
    assert len(llm.calls) == 1


def test_account_error_stops_further_calls(cfg):
    keys = add_crs(cfg, [XR_DSR] + RETX)
    llm = FakeLlm(sm.http_error(400, "credit balance is too low"))
    with Store(cfg.db_path) as st:
        stats = ds.discuss(st, cfg, keys, source(cfg), llm)
    assert len(llm.calls) == 1 and len(stats.failed) == 1 and stats.passages_only == 1


def test_missing_meeting_is_reported_not_fatal(cfg):
    keys = add_crs(cfg, [("38.331", "1", "-", "R2-2500001", "RAN2#999", "x", "y")])
    with Store(cfg.db_path) as st:
        stats = ds.discuss(st, cfg, keys, source(cfg), FakeLlm())
    assert stats.no_discussion == 1


# ---- the FTP listing picker (no network: fake session) -----------------------------------------------

def test_pick_newest_report_chair_notes_and_tdoc_list(cfg):
    base = "https://www.3gpp.org/ftp/tsg_ran/WG2_RL2/TSGR2_136"

    def page(rows):
        cls = 'class="file" '                    # files carry this class, folders do not
        body = "".join(f'<a {"" if d else cls}href="{base}/{p}">x</a>' for p, d in rows)
        return f"<html><table><tbody>{body}</tbody></table></html>"

    pages = {
        f"{base}/": page([("Report", True), ("Inbox", True), ("Tdoclist", True), ("Docs", True)]),
        f"{base}/Report": page([("Report/Skeleton_Report_v04.zip", False), ("Report/Skeleton_Report_v05.zip", False),
                                ("Report/Session_report_NTN.docx", False)]),
        f"{base}/Inbox": page([("Inbox/Chairs_Notes", True), ("Inbox/Drafts", True)]),
        f"{base}/Inbox/Chairs_Notes": page([("Inbox/Chairs_Notes/RAN2_ChairNotes.docx", False)]),
        f"{base}/Tdoclist": page([("Tdoclist/TDoc_List_Meeting_2026-11-13.xlsx", False),
                                  ("Tdoclist/TDoc_List_Meeting_RAN2%23136.xlsx", False)]),
    }

    class R:
        def __init__(self, text):
            self.text, self.content = text, text.encode()

        def raise_for_status(self):
            pass

    class S:
        urls = []

        def get(self, url, timeout=None):
            S.urls.append(url)
            return R(pages[url])

    cfg.request_delay_s = 0
    picks = ds.MeetingSource(cfg, session=S())._pick(f"{base}/")
    names = [p.rsplit("/", 1)[-1] for p in picks]
    assert "Skeleton_Report_v05.zip" in names and "Skeleton_Report_v04.zip" not in names
    assert "Session_report_NTN.docx" in names and "RAN2_ChairNotes.docx" in names
    assert "TDoc_List_Meeting_RAN2%23136.xlsx" in names and len([n for n in names if n.endswith(".xlsx")]) == 1
    assert not any("Drafts" in u for u in S.urls) and not any("/Docs" in u for u in S.urls)


# ---- card and email ----------------------------------------------------------------------------------

def test_card_shows_claims_with_sources_and_email_line(cfg):
    from cr_watcher.notify import notify_run
    from cr_watcher.web.app import create_app
    keys = add_crs(cfg, [XR_DSR, UNKNOWN])
    with Store(cfg.db_path) as st:
        ds.discuss(st, cfg, keys, source(cfg), FakeLlm())
        impact = {x: sm.LayerImpact("None", "-") for x in sm.UE_LAYERS}
        impact["RRC"] = sm.LayerImpact("High", "new behaviour")
        st.save_ai(keys[0], "ok", sm.AiResult("Summary.", impact, "Monitor", "S", "High"), model="f",
                   prompt_version="t", input_hash="h")
        rt.route_all(st, cfg, keys)
        notify_run(st, cfg, 1, keys)
    app = create_app(cfg, None, offline_sources=[("w1", FIXTURES)], allow_live=False)
    app.testing = True
    c = app.test_client()
    page = c.get("/cr/38.331/5928", **HOST).get_data(as_text=True)
    assert "Concern from Xiaomi; not pursued" in page and 'href="#P1"' in page and 'id="P1"' in page
    assert "<strong>Nokia, Huawei</strong>" in page and "Proposed by:</strong> Ericsson" in page
    assert "No recorded discussion" in c.get("/cr/38.331/9999", **HOST).get_data(as_text=True)
    high = next((cfg.outbox_dir / "run1").glob("*high*.html")).read_text(encoding="utf-8")
    assert "Discussion:</strong> Concern from Xiaomi; not pursued" in high


def test_weekly_run_offline_does_not_fail(monkeypatch, cfg, capsys):
    from cr_watcher import main as cli
    from conftest import WEEK2
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    cli.main(["--offline", str(FIXTURES), "backfill"])
    assert cli.main(["--offline", str(WEEK2), "run"]) == 0
    assert "Discussions:" in capsys.readouterr().out


def test_remarks_html_breaks_cleaned():
    chain = ds.revision_chain([{"rev": "-", "wg_doc": "R2-1", "wg_meeting": "m", "wg_status": "agreed", "tsg_doc": "",
                                "tsg_status": "", "wg_source": "x"}],
                              {"R2-1": {"Secretary Remarks": "Source modified<br/><br/>Original source : Ericsson"}})
    assert chain[0]["remarks"] == "Source modified; Original source : Ericsson"
