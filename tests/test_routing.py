"""Phase 9 tests: routing table, file validation, pre-filter, overrides, AI suggestion, UI.

owners.yaml / product.yaml: tests/fixtures/routing/ (copies of the placeholder files).
"""

import json
import re
import shutil

import pytest

from cr_watcher import routing as rt
from cr_watcher.diff import Event
from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.report import write_digest
from cr_watcher.store import Store

from conftest import FIXTURES

OWNERS = rt.load_owners(FIXTURES / "routing" / "owners.yaml")
PRODUCT = rt.load_product(FIXTURES / "routing" / "product.yaml")


def cr(spec, wi="", category="F", cr_no="1", rev="-", title="t"):
    return {"spec": spec, "cr_no": cr_no, "rev": rev, "category": category, "title": title, "wi": wi}


def tags(features=(), gens=("NR",)):
    return {"generation": list(gens), "layer": [], "feature": list(features)}


# ---- the routing table of 15 example CRs ------------------------------------------------------
# (spec, clauses, features, wi) -> (owner, notify, rule number or "fallback")
TABLE = [
    ("38.331", "5.3.5.3, 6.3.2", [], "", "rrc_nr", [], 1),          # clause rule beats spec rule
    ("38.331", "6.3.2", [], "", "rrc_nr", [], 8),                   # spec rule
    ("38.331", "5.3.5.13", ["NTN"], "", "rrc_nr", [], 1),           # clause rule beats feature rule
    ("38.331", "6.3.2", ["NTN"], "", "ntn", ["rrc_nr", "l2"], 3),   # feature rule + notify
    ("36.331", "5.2.2", ["IoT NTN"], "", "ntn", ["rrc_lte", "nas"], 4),
    ("24.501", "5.5.1.2.2, 9.11.3.1", [], "", "nas", [], 2),        # NAS clause rule
    ("24.501", "", [], "", "nas", [], 6),                           # no cover sheet: spec rule
    ("24.301", "5.6.1.5", [], "", "nas", [], 7),
    ("38.321", "5.4", [], "", "l2", [], 12),                         # wildcard spec 38.32?
    ("36.323", "", [], "", "l2", [], 13),
    ("38.213", "13", [], "", "phy", [], 14),
    ("36.211", "", [], "", "phy", [], 15),
    ("38.300", "", [], "NR_NTN_enh-Core, TEI19", "ntn", [], 5),      # work-item rule beats spec rule
    ("38.304", "5.2", [], "", None, [], "fallback"),                 # nothing matches
    ("38.331", "6.3.3", ["RedCap"], "", "rrc_nr", [], 8),            # feature without a rule
]


@pytest.mark.parametrize("spec, clauses, features, wi, owner, notify, rule", TABLE)
def test_routing_table(spec, clauses, features, wi, owner, notify, rule):
    r = rt.route(OWNERS, cr(spec, wi=wi), tags(features), {"clauses": clauses})
    if rule == "fallback":
        assert r is None
        assert rt.fallback_route(OWNERS).owner == "triage"
        return
    assert (r.owner, r.notify, r.source) == (owner, notify, "rule")
    assert r.rule_id.startswith(f"rule {rule} (")


def test_clause_splitting():
    assert rt.split_clauses("5.5.4.15a, 6.3.2 and 6.3.3; Annex G.") == ["5.5.4.15a", "6.3.2", "6.3.3", "Annex G"]


# ---- validation of owners.yaml / product.yaml ---------------------------------------------------

def write(tmp_path, text, name="owners.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


GOOD_MODULES = 'modules:\n  a: {lead: A, email: "a@x.com"}\n  b: {lead: B, email: "b@x.com"}\n'


@pytest.mark.parametrize("body, msg", [
    ('rules:\n  - {spec: "38.331", owner: zz}\nfallback: {owner: a}\n', "unknown module 'zz'"),
    ('rules:\n  - {spec: "38.331", owner: a, notify: [q]}\nfallback: {owner: a}\n', "rule 1 notify uses unknown module 'q'"),
    ('rules:\n  - {spec: "38.331", owner: a}\n  - {spec: "38.331", owner: b}\nfallback: {owner: a}\n', "rule 2 duplicates rule 1"),
    ('rules:\n  - {clauses: "5.3*", owner: a}\nfallback: {owner: a}\n', "clauses but no spec"),
    ('rules:\n  - {spec: "38.331", ownr: a}\nfallback: {owner: a}\n', "unknown key"),
    ('rules:\n  - {spec: "38.331", owner: a}\n', "fallback"),
    ('rules:\n  - {owner: a}\nfallback: {owner: a}\n', "matches nothing"),
])
def test_owners_validation(tmp_path, body, msg):
    with pytest.raises(rt.RoutingError, match=re.escape(msg)):
        rt.load_owners(write(tmp_path, GOOD_MODULES + body))


def test_bad_email_and_missing_file(tmp_path):
    with pytest.raises(rt.RoutingError, match="bad email 'nobody'"):
        rt.load_owners(write(tmp_path, 'modules:\n  a: {lead: A, email: nobody}\nfallback: {owner: a}\n'))
    with pytest.raises(rt.RoutingError, match="not found"):
        rt.load_owners(tmp_path / "missing.yaml")


def test_product_validation(tmp_path):
    with pytest.raises(rt.RoutingError, match="needs a condition and a reason"):
        rt.load_product(write(tmp_path, "generations: [NR]\nprefilter:\n  - {category: D}\n", "product.yaml"))
    with pytest.raises(rt.RoutingError, match="exactly one"):
        rt.load_product(write(tmp_path, "generations: [NR]\nprefilter:\n  - {category: D, generation: [2G], reason: x}\n",
                              "product.yaml"))


def test_placeholder_files_in_repo_are_valid():
    root = FIXTURES.parent.parent
    rt.load_owners(root / "owners.yaml")
    rt.load_product(root / "product.yaml")


# ---- pre-filter ----------------------------------------------------------------------------------

def ai(**ratings):
    impact = {layer: {"rating": ratings.get(layer, "None")} for layer in rt.UE_LAYERS}
    return {"status": "ok", "impact": impact}


@pytest.mark.parametrize("c, t, a, expected", [
    (cr("38.331", category="D"), tags(), None, (True, "editorial")),
    (cr("38.331"), tags(), ai(RRC="Low"), (True, "no UE impact (AI)")),
    (cr("38.331"), tags(), ai(RRC="Medium"), (False, "")),
    (cr("25.331"), tags(gens=["3G"]), None, (True, "not in product")),
    (cr("38.331"), tags(gens=["6G"]), None, (True, "generation 6G not in product")),
    (cr("38.331"), tags(["Sidelink"]), None, (True, "feature Sidelink not in product")),
    (cr("38.331"), tags(["RedCap"]), None, (False, "")),                 # undecided: kept
    (cr("38.331"), tags(["NTN"], gens=["NR", "multi-RAT"]), None, (False, "")),
    (cr("38.331"), tags(), {"status": "AI unavailable", "impact": {}}, (False, "")),
])
def test_prefilter_reasons(c, t, a, expected):
    assert rt.prefilter(PRODUCT, c, t, a) == expected


# ---- storage: re-route, reassignment, restore, AI suggestion -------------------------------------

def store_crs(cfg, rows):
    recs = []
    for spec, cr_no, rev, wi, title in rows:
        vals = {k: "" for k in RECORD_FIELDS}
        vals.update(spec=spec, cr_no=cr_no, rev=rev, category="F", release="Rel-19", title=title, wi=wi)
        recs.append(CrRecord(**vals))
    from cr_watcher.tags import TagRules
    with Store(cfg.db_path) as st:
        st.upsert(recs)
        st.replace_rule_tags(recs, TagRules({}))
    return [r.key for r in recs]


def view(cfg, key):
    owners = rt.load_owners(cfg.owners_file)
    with Store(cfg.db_path) as st:
        return rt.effective_route(st.routes_by_key()[key], st.cr_overrides(key[0], key[1]), owners)


def test_reassignment_survives_rerun_and_new_revision(cfg):
    keys = store_crs(cfg, [("38.331", "100", "-", "", "Fix measurement config")])
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys)
        st.add_override(keys[0], "owner", "rrc_nr", "ntn", "Priya", "NTN-only IE")
        rt.route_all(st, cfg, keys)                           # next run: rules say rrc_nr again
    v = view(cfg, keys[0])
    assert v["owner"] == "ntn" and v["source"] == "lead" and v["auto_owner"] == "rrc_nr"
    assert v["rule_id"] == "reassigned by Priya" and v["owner_lead"] == "[NTN lead]"
    keys2 = store_crs(cfg, [("38.331", "100", "1", "", "Fix measurement config")])   # rev 1 arrives
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys2)
    assert view(cfg, keys2[0])["owner"] == "ntn"


def test_editing_owners_yaml_reroutes(cfg, tmp_path):
    keys = store_crs(cfg, [("38.321", "7", "-", "", "MAC fix"), ("38.213", "8", "-", "", "PHY fix")])
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys)
        st.add_override(keys[1], "owner", "phy", "triage", "Ravi")
    assert view(cfg, keys[0])["owner"] == "l2"
    edited = tmp_path / "owners.yaml"
    shutil.copy(cfg.owners_file, edited)
    edited.write_text(edited.read_text().replace('{spec: "38.32?", owner: l2}', '{spec: "38.32?", owner: phy}'))
    cfg.owners_file = edited
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys)
    assert view(cfg, keys[0])["owner"] == "phy"          # follows the edited file
    assert view(cfg, keys[1])["owner"] == "triage"       # manual reassignment kept


def test_restore_prefiltered(cfg):
    keys = store_crs(cfg, [("38.331", "9", "-", "", "Sidelink fix")])
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys)
    v = view(cfg, keys[0])
    assert v["prefiltered"] and v["reason"] == "feature Sidelink not in product"
    with Store(cfg.db_path) as st:
        st.add_override(keys[0], "prefilter", "prefiltered", "restored", "Priya")
        rt.route_all(st, cfg, keys)
    v = view(cfg, keys[0])
    assert not v["prefiltered"] and v["restored"]["who"] == "Priya"


class OwnerLlm:
    model = "fake"

    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def complete(self, system, messages):
        self.calls += 1
        assert "phy" in system and "38.304" in messages[0]["content"]
        return self.answer


def test_ai_suggests_owner_only_when_no_rule_matches(cfg):
    keys = store_crs(cfg, [("38.304", "5", "-", "", "Idle mode fix"), ("38.331", "6", "-", "", "RRC fix")])
    llm = OwnerLlm('{"owner": "phy", "reason": "cell reselection measurements"}')
    with Store(cfg.db_path) as st:
        stats = rt.route_all(st, cfg, keys, llm)
        rt.route_all(st, cfg, keys, llm)                 # same owners.yaml: not asked again
    assert llm.calls == 1 and stats.by_source == {"ai-suggested": 1, "rule": 1}
    v = view(cfg, keys[0])
    assert v["owner"] == "phy" and v["source"] == "ai-suggested"


def test_bad_ai_suggestion_falls_back(cfg):
    keys = store_crs(cfg, [("38.304", "5", "-", "", "Idle mode fix")])
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys, OwnerLlm('{"owner": "marketing"}'))
    assert view(cfg, keys[0])["owner"] == "triage" and view(cfg, keys[0])["source"] == "fallback"


def test_broken_owners_file_skips_routing(cfg, tmp_path):
    cfg.owners_file = write(tmp_path, "modules: {}\n")
    keys = store_crs(cfg, [("38.331", "1", "-", "", "x")])
    with Store(cfg.db_path) as st:
        stats = rt.route_all(st, cfg, keys)
    assert "skipped" in stats.summary_line and "modules" in stats.error


# ---- weekly run, digest, web ---------------------------------------------------------------------

def test_weekly_run_routes_new_crs(monkeypatch, cfg, capsys):
    from cr_watcher import main as cli
    from conftest import WEEK2
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    cli.main(["--offline", str(FIXTURES), "backfill"])
    assert cli.main(["--offline", str(WEEK2), "run"]) == 0
    assert "Routing: 2 CRs" in capsys.readouterr().out
    html = (cfg.output_dir / "latest.html").read_text(encoding="utf-8")
    assert "→ <span class=\"who\">" in html


def test_digest_shows_owner_and_prefilter(cfg):
    keys = store_crs(cfg, [("38.331", "100", "-", "", "NTN fix"), ("38.331", "101", "-", "", "Sidelink fix")])
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys)
        run_id = st.start_run("run")
        st.add_events(run_id, [Event(*k, "new") for k in keys])
        st.finish_run(run_id, ["38.331"], [])
        html = write_digest(st, cfg, run_id).read_text(encoding="utf-8")
    assert '<span class="who">[NTN lead]</span>' in html and "notify [RRC NR lead], [L2 lead]" in html
    assert "pre-filtered: feature Sidelink not in product" in html and "prefiltered" in html
    assert "1 of 2 are" in html


HOST = {"base_url": "http://127.0.0.1:8765"}


@pytest.fixture
def client(cfg):
    from cr_watcher.web.app import create_app
    app = create_app(cfg, None, offline_sources=[], allow_live=False)
    app.testing = True
    return app.test_client()


def token(page):
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


def test_web_reassign_and_restore(cfg, client):
    keys = store_crs(cfg, [("38.331", "101", "-", "", "Sidelink fix")])
    with Store(cfg.db_path) as st:
        rt.route_all(st, cfg, keys)
    page = client.get("/cr/38.331/101", **HOST).get_data(as_text=True)
    assert "Owner: <strong>[RRC NR lead]</strong>" in page and "Pre-filtered" in page
    url = "/cr/38.331/101/-/route"
    tok = token(page)
    client.post(url, data={"csrf_token": tok, "action": "reassign", "owner": "nobody", "who": "P"}, **HOST)
    with Store(cfg.db_path) as st:
        assert st.overrides_by_key() == {}                    # unknown module refused
    page = client.post(url, data={"csrf_token": tok, "action": "reassign", "owner": "l2", "who": "Priya",
                                  "comment": "MAC side"}, **HOST, follow_redirects=True).get_data(as_text=True)
    assert "Owner: [RRC NR lead] → [L2 lead] (Priya)" in page and "reassigned by Priya" in page
    page = client.post(url, data={"csrf_token": tok, "action": "restore", "who": "Priya"}, **HOST,
                       follow_redirects=True).get_data(as_text=True)
    assert "Restored" in page and "restored by Priya" in page
    # search: pre-filtered filter no longer lists it; owner filter uses the reassignment
    assert "Sidelink fix" not in client.get("/crs?prefiltered=yes", **HOST).get_data(as_text=True)
    assert "Sidelink fix" in client.get("/crs?owner=l2", **HOST).get_data(as_text=True)


def test_settings_shows_files_and_tests_a_cr(cfg, client):
    store_crs(cfg, [("38.331", "100", "-", "", "NTN fix"), ("38.331", "100", "1", "", "NTN fix")])
    page = client.get("/settings", **HOST).get_data(as_text=True)
    assert "Both files are valid." in page and "rrc-nr.lead@example.com" in page and "generations: [LTE, NR]" in page
    page = client.get("/settings?t_spec=38.331&t_cr=100", **HOST).get_data(as_text=True)
    assert "TS 38.331 CR 100 rev 1" in page and "[NTN lead]" in page          # newest revision and "rule 3 (feature=NTN)" in page
    page = client.get("/settings?t_spec=38.331&t_clauses=5.3.5.3", **HOST).get_data(as_text=True)
    assert "Not a stored CR" in page and "rule 1 (spec=38.331, clauses=5.3.5*)" in page
