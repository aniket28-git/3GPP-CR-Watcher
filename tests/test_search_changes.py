"""Phase 12.8: search inside the exact text changes of stored CRs."""

import sqlite3

import pytest
import yaml

from cr_watcher.changes import extract_changes, search_changes
from cr_watcher.config import load_config
from cr_watcher.enrich import pick_word_file
from cr_watcher.parse import CrRecord
from cr_watcher.store import Store
from cr_watcher.web.app import create_app

from conftest import FIXTURES

COVERS = FIXTURES / "coversheets"
DOCS = {("24.501", "5900", "1"): "C1-257789",     # inserts " over Uu", "-Uu" (V2X)
        ("38.213", "0700", "-"): "R1-2509715",    # deletes "n NTN"
        ("38.323", "0151", "1"): "R2-2509472"}    # inserts a NOTE about the "PDCP SN gap report"


@pytest.fixture
def db(cfg):
    with Store(cfg.db_path) as st:
        st.upsert([CrRecord(spec=k[0], cr_no=k[1], rev=k[2], wg_doc=t, title=f"CR {k[1]}") for k, t in DOCS.items()])
        for k, t in DOCS.items():
            st.save_changes(k, t, extract_changes(pick_word_file((COVERS / f"{t}.zip").read_bytes(), t)[1]))
    con = sqlite3.connect(cfg.db_path)
    con.row_factory = sqlite3.Row
    yield cfg, con
    con.close()


def test_finds_inserted_words_case_insensitive(db):
    _, con = db
    found = search_changes(con, "OVER UU")
    assert list(found) == [("24.501", "5900", "1")] and found[("24.501", "5900", "1")]["hits"] >= 3
    hit = found[("24.501", "5900", "1")]
    assert hit["clause"].startswith("5.5.1.2.2")
    marked = [text for kind, pieces in hit["segments"] for text, on in pieces if on]
    assert marked and all(m.lower() == "over uu" for m in marked)


def test_part_selects_inserted_deleted_or_context(db):
    _, con = db
    assert ("38.213", "0700", "-") in search_changes(con, "n NTN", "del")
    assert ("38.213", "0700", "-") not in search_changes(con, "n NTN", "ins")
    # "PDCP SN gap report" is inside an inserted NOTE; "V2X" only in unchanged context of the CT1 CR
    assert ("38.323", "0151", "1") in search_changes(con, "gap report", "ins")
    assert ("24.501", "5900", "1") not in search_changes(con, "registration request", "changed")
    assert ("24.501", "5900", "1") in search_changes(con, "registration request", "any")
    assert search_changes(con, "   ") == {} and search_changes(con, "no-such-words-anywhere") == {}


def test_search_page_filters_and_shows_snippet(db, tmp_path):
    cfg, _ = db
    f = tmp_path / "c.yaml"
    f.write_text(yaml.safe_dump({"specs": ["24.501", "38.213", "38.323"], "db_path": str(cfg.db_path),
                                 "cache_dir": str(cfg.cache_dir), "output_dir": str(cfg.output_dir)}))
    c = create_app(load_config(f), f, offline_sources=[("w", FIXTURES)], allow_live=False).test_client()
    host = {"base_url": "http://127.0.0.1:8765"}
    html = c.get("/crs?ctext=gap+report&cpart=ins", **host).get_data(as_text=True)
    assert "1 revision" in html and "0151" in html and "<mark>gap report</mark>" in html
    assert "1 match in the changes" in html
    none = c.get("/crs?ctext=nothing-like-this", **host).get_data(as_text=True)
    assert "0 revisions" in none and "No CRs match" in none
    combined = c.get("/crs?ctext=over+Uu&spec=38.323", **host).get_data(as_text=True)   # AND with other filters
    assert "0 revisions" in combined
    assert c.get("/crs?ctext=Uu&cpart=bogus", **host).status_code == 200                # unknown part -> default
