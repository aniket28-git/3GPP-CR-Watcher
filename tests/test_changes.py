"""Phase 12.4: exact text changes from the tracked changes in real CR Word files (offline)."""

import io
import zipfile

import pytest

from cr_watcher.changes import NONE_FOUND, OK, changes_view, extract_changes
from cr_watcher.enrich import TDocDownloader, enrich, pick_word_file
from cr_watcher.parse import CrRecord
from cr_watcher.store import Store

from conftest import FIXTURES

COVERS = FIXTURES / "coversheets"


def docx_of(tdoc: str) -> bytes:
    return pick_word_file((COVERS / f"{tdoc}.zip").read_bytes(), tdoc)[1]


def test_ct1_insertions_grouped_by_clause():
    ch = extract_changes(docx_of("C1-257789"))
    assert ch.status == OK and ch.deleted_words == 0 and ch.inserted_words > 20
    clauses = [p.clause for p in ch.paragraphs]
    assert "5.5.1.2.2 Initial registration initiation" in clauses
    assert "9.11.3.1 5GMM capability" in clauses
    first = ch.paragraphs[0].segments
    assert ["ins", " over Uu"] in first and first[0][0] == "same"    # unchanged context kept around the insertion


def test_ran2_deletions_and_localised_heading_styles():
    ch = extract_changes(docx_of("R2-2509472"))
    assert ch.status == OK and ch.deleted_words >= 1
    assert {p.clause for p in ch.paragraphs} >= {"3.1 Definitions", "4.2.2 PDCP entities"}
    # this document's headings use numbered style ids ("4" = heading 3) - found via styles.xml
    big = extract_changes(docx_of("R2-2410968"))
    assert "– SatelliteId" in {p.clause for p in big.paragraphs}
    assert all(p.clause for p in big.paragraphs[5:])                    # headings were recognised


def test_ran1_pure_deletion():
    ch = extract_changes(docx_of("R1-2509715"))
    assert ch.status == OK and ch.inserted_words == 0 and ch.deleted_words == 2
    assert any(k == "del" for k, _ in ch.paragraphs[0].segments)
    assert ch.paragraphs[0].segments[0][1].startswith("… ")             # long context is trimmed


def test_cr_without_track_changes():
    assert extract_changes(docx_of("C1-266675")).status == NONE_FOUND


def test_drm_file_is_an_error_not_a_crash():
    with pytest.raises(ValueError):
        extract_changes(docx_of("C1-266671"))


def make_docx(body_xml: str) -> bytes:
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", f'<w:document {ns}><w:body>{body_xml}</w:body></w:document>')
    return buf.getvalue()


def test_moves_hyperlinks_and_separators():
    xml = (
        '<w:p><w:pPr><w:pStyle w:val="Heading3"/></w:pPr><w:r><w:t>5.3.5.3 Reception</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>* * * Next change * * *</w:t></w:r></w:p>'
        '<w:p><w:r><w:t xml:space="preserve">the UE shall </w:t></w:r>'
        '<w:del><w:r><w:delText>start</w:delText></w:r></w:del>'
        '<w:hyperlink><w:ins><w:r><w:t>restart</w:t></w:r></w:ins></w:hyperlink>'
        '<w:r><w:t xml:space="preserve"> timer T304</w:t></w:r></w:p>'
        '<w:p><w:moveFrom><w:r><w:t>old place</w:t></w:r></w:moveFrom><w:moveTo><w:r><w:t>new place</w:t></w:r></w:moveTo></w:p>'
        '<w:p><w:r><w:t>unchanged paragraph</w:t></w:r></w:p>')
    ch = extract_changes(make_docx(xml))
    assert len(ch.paragraphs) == 2 and all(p.clause == "5.3.5.3 Reception" for p in ch.paragraphs)
    assert ch.paragraphs[0].segments == [["same", "the UE shall "], ["del", "start"], ["ins", "restart"],
                                         ["same", " timer T304"]]
    assert ch.paragraphs[1].segments == [["del", "old place"], ["ins", "new place"]]


def test_enrich_stores_changes_and_fills_missing_ones(cfg):
    rec = CrRecord(spec="38.323", cr_no="0151", rev="1", wg_doc="R2-2509472", wg_meeting="RAN2#132")
    with Store(cfg.db_path) as st:
        st.upsert([rec])
        dl = TDocDownloader(cfg, offline_dirs=[COVERS])
        enrich(st, cfg, [rec.key], dl)
        row = st.db.execute("SELECT * FROM cr_changes").fetchone()
        assert row["status"] == OK and row["wg_doc"] == "R2-2509472" and row["deleted_words"] >= 1
        view = changes_view(row)
        assert view["groups"][0]["clause"] == "3.1 Definitions" and view["n"] >= 3

        # a cover sheet read before Phase 12.4 (no changes row) is read again, not skipped
        st.db.execute("DELETE FROM cr_changes"); st.db.commit()
        stats = enrich(st, cfg, [rec.key], dl)
        assert stats.skipped == 0 and st.db.execute("SELECT COUNT(*) FROM cr_changes").fetchone()[0] == 1
        stats = enrich(st, cfg, [rec.key], dl)                          # now complete -> skipped
        assert stats.skipped == 1
