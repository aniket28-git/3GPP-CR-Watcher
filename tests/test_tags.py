"""Phase 6: generation / layer / feature tags and bundles."""

import glob
from dataclasses import replace

import pytest

from cr_watcher import main as cli
from cr_watcher.parse import CrRecord, parse_page
from cr_watcher.store import Store
from cr_watcher.tags import TagRules, bundles

from conftest import FIXTURES, WEEK2


def fixture_records() -> dict:
    out = {}
    for f in sorted(glob.glob(str(FIXTURES / "portal_*.html"))):
        for r in parse_page(open(f, encoding="utf-8").read()).records:
            out[r.key] = r
    return out


RECORDS = fixture_records()
RULES = TagRules()

# 20 real CRs from the saved portal pages, tags checked by hand:
# (spec, cr_no, rev) -> (generations, layers, features)
EXPECTED = {
    ("24.501", "7296", "1"): ({"NR"}, {"NAS"}, set()),
    ("24.501", "7297", "1"): ({"NR"}, {"NAS"}, set()),
    ("24.301", "4772", "-"): ({"LTE"}, {"NAS"}, set()),
    ("24.301", "4773", "-"): ({"LTE"}, {"NAS"}, {"NTN"}),                      # S&F satellite
    ("24.301", "4776", "-"): ({"LTE", "multi-RAT"}, {"NAS"}, set()),           # SRVCC to CS
    ("36.300", "1454", "-"): ({"LTE"}, {"Stage 2"}, {"NTN", "IoT NTN", "NB-IoT", "LTE-M"}),
    ("36.300", "1452", "1"): ({"LTE"}, {"Stage 2"}, {"NTN", "IoT NTN"}),
    ("36.300", "1450", "-"): ({"LTE", "multi-RAT"}, {"Stage 2"}, {"SON/MDT"}),  # MRO in EN-DC
    ("36.331", "5235", "-"): ({"LTE"}, {"RRC"}, {"NTN", "IoT NTN"}),
    ("36.331", "5233", "-"): ({"LTE", "multi-RAT"}, {"RRC"}, {"SON/MDT"}),      # inter-RAT E-UTRA -> NR
    ("36.331", "5234", "-"): ({"LTE"}, {"RRC"}, set()),
    ("38.300", "1212", "1"): ({"NR"}, {"Stage 2"}, {"Ambient IoT"}),
    ("38.300", "1216", "1"): ({"NR"}, {"Stage 2"}, set()),
    ("38.321", "2227", "-"): ({"NR"}, {"MAC"}, {"MIMO"}),
    ("38.321", "2224", "-"): ({"NR"}, {"MAC"}, {"LP-WUS"}),
    ("38.322", "0078", "-"): ({"NR"}, {"RLC"}, {"XR"}),
    ("38.323", "0150", "2"): ({"NR"}, {"PDCP"}, {"Sidelink"}),
    ("38.331", "5950", "1"): ({"NR"}, {"RRC"}, {"NTN"}),
    ("38.331", "5947", "3"): ({"NR"}, {"RRC"}, {"AI/ML"}),
    ("38.331", "5946", "-"): ({"NR"}, {"RRC"}, {"LP-WUS"}),
}


@pytest.mark.parametrize("key", list(EXPECTED))
def test_hand_checked_tags(key):
    tags = RULES.tag(RECORDS[key])
    got = tuple({t.value for t in tags if t.kind == k} for k in ("generation", "layer", "feature"))
    assert got == EXPECTED[key]
    assert all(t.source == "rule" for t in tags)


def test_every_fixture_row_has_a_generation_and_a_layer():
    for rec in RECORDS.values():
        kinds = {t.kind for t in RULES.tag(rec)}
        assert {"generation", "layer"} <= kinds, rec.key


@pytest.mark.parametrize("spec,gens,layer", [
    ("38.213", ["NR"], "PHY"), ("36.212", ["LTE"], "PHY"), ("36.321", ["LTE"], "MAC"),
    ("36.304", ["LTE"], "RRC"), ("25.331", ["3G"], "RRC"), ("44.018", ["2G"], "RRC"),
    ("24.008", ["2G", "3G"], "NAS"), ("23.501", [], "Other"),
])
def test_spec_maps(spec, gens, layer):
    assert RULES.generations(spec, "") == gens
    assert RULES.layers(spec) == [layer]


def test_config_overrides_replace_defaults():
    rules = TagRules({"features": {"Satellite NAS": r"S&F satellite"},
                      "generation_map": {"38.": ["NR"], "39.": ["6G"]}})
    assert rules.feature_tags("NAS COUNT handling for S&F satellite operation") == ["Satellite NAS"]
    assert rules.generations("39.101", "") == ["6G"]
    assert rules.generations("36.331", "") == []          # 36. no longer in the replaced map


BASE = CrRecord(spec="38.331", cr_no="6000", rev="-", wi="NR_NTN_enh-Core", tsg_meeting="RAN#114",
                title="NTN fix", wg_doc="R2-1")


def test_bundles_need_two_specs_and_skip_catch_all_work_items():
    a = BASE
    b = replace(BASE, spec="38.321", cr_no="1300")
    c = replace(BASE, spec="38.213", cr_no="0500", wi="NR_NTN_enh-Core, TEI19")
    lone = replace(BASE, spec="38.331", cr_no="6001", wi="NR_RedCap-Core")
    tei = replace(BASE, spec="38.300", cr_no="1300", wi="TEI19")
    other_meeting = replace(BASE, spec="38.300", cr_no="1301", tsg_meeting="RAN#115")
    out = bundles([a, b, c, lone, tei, other_meeting], RULES)
    assert len(out) == 1
    assert out[0]["wi"] == "NR_NTN_enh-Core" and out[0]["meeting"] == "RAN#114"
    assert out[0]["specs"] == {"38.331": 1, "38.321": 1, "38.213": 1}
    assert RULES.bundle_key(replace(BASE, tsg_meeting="", wg_meeting="RAN2#136")) == ("NR_NTN_enh-Core", "RAN2#136")


def test_tags_stored_on_backfill_and_retag(monkeypatch, cfg):
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    assert cli.main(["--offline", str(FIXTURES), "backfill"]) == 0
    with Store(cfg.db_path) as st:
        tags = st.tags_by_key()
        assert len(tags) == st.count() == 50
        assert set(tags[("36.331", "5235", "-")]["feature"]) == {"NTN", "IoT NTN"}
        # a manual tag survives a retag
        st.db.execute("INSERT INTO cr_tag VALUES ('38.331','5946','-','feature','Power saving','manual')")
        st.db.commit()
    cfg.tag_rules = {"features": {"LPWUS only": r"LP-WUS"}}
    assert cli.main(["retag"]) == 0
    with Store(cfg.db_path) as st:
        feats = set(st.tags_by_key()[("38.331", "5946", "-")]["feature"])
        assert feats == {"LPWUS only", "Power saving"}


def test_web_search_filters_by_tags(tmp_path, cfg):
    from test_web import HOST
    from cr_watcher.web.app import create_app
    from cr_watcher.service import backfill
    from cr_watcher.fetch import Fetcher
    backfill(cfg, Fetcher(cfg, offline_dir=FIXTURES), cfg.specs)
    client = create_app(cfg).test_client()
    html = client.get("/crs?feature=IoT+NTN", **HOST).get_data(as_text=True)
    assert ">5235<" in html and ">1454<" in html and ">5950<" not in html
    html = client.get("/crs?gen=multi-RAT&layer=RRC", **HOST).get_data(as_text=True)
    assert ">5233<" in html and ">5232<" in html and ">1450<" not in html
    detail = client.get("/cr/38.322/0076", **HOST).get_data(as_text=True)
    assert "Related CRs" in detail and ">0075<" in detail     # same WI NR_XR_Ph3-Core, RAN2#135


def test_digest_has_tag_chips_and_filter_bar(monkeypatch, cfg):
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    cli.main(["--offline", str(FIXTURES), "backfill"])
    cli.main(["--offline", str(WEEK2), "run"])
    html = next(cfg.output_dir.glob("cr-digest-*-run2.html")).read_text(encoding="utf-8")
    assert 'data-feat="NTN"' in html and '<span class="tag g">NR</span>' in html
    assert 'id="filters"' in html and "<option>AI/ML</option>" in html
