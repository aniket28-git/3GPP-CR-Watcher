"""Phase 7 tests: cover sheets read from real CR TDocs saved in tests/fixtures/coversheets.

The zips were downloaded on 3 Dec 2026 by tools/spike_coversheets.py:
    R2-2509476  38.331 CR 5618 rev 2   RAN2, NTN eventD2, other core spec ticked (38.306 CR 1397)
    R2-2509472  38.323 CR 0151 rev 1   RAN2, L2 (PDCP)
    R1-2509715  38.213 CR 0748 rev -   RAN1
    C1-257789   24.501 CR 7060 rev 1   CT1, no impact analysis, "N" ticked everywhere
    R2-2411241  36.300 CR 1415 rev -   RAN2, "isolated impact" wording
    R2-2410968  36.331 CR 5065 rev 1   RAN2, long summary without an impact-analysis heading
    legacy_doc_R1-2509715.zip          the R1 CR saved as a legacy .doc (by LibreOffice), since
                                       none of the 16 TDocs in the spike held a real .doc
    redirect_*.html                    the portal's JavaScript redirect pages
Added after the first live check of 100 CRs (3 Dec 2026):
    C1-266667   24.301 CR 4759 rev 1   form lost its "Reason for change:" label cell
    C1-266675   24.501 CR 7296 rev 1   author left reason/summary/consequences blank
    C1-266671   24.501 CR 7274 rev 1   .docx is a NASCA DRM container (unreadable)
"""

import io
import zipfile

import pytest
import requests

from cr_watcher import enrich as en
from cr_watcher.diff import Event
from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.report import write_digest
from cr_watcher.service import event_keys
from cr_watcher.store import Store

from conftest import FIXTURES

COVERS = FIXTURES / "coversheets"
TDOCS = ["R2-2509476", "R2-2509472", "R1-2509715", "C1-257789", "R2-2411241", "R2-2410968"]


def zip_bytes(tdoc: str) -> bytes:
    return (COVERS / f"{tdoc}.zip").read_bytes()


def cover_of(tdoc: str) -> en.CoverSheet:
    return en.read_cover(zip_bytes(tdoc), tdoc)


# ---- extraction from the real cover sheets ----------------------------------------------------

@pytest.mark.parametrize("tdoc", TDOCS)   # runs the test once per TDoc
def test_every_field_extracted(tdoc):
    c = cover_of(tdoc)
    assert c.status == en.OK
    assert c.reason and c.summary and c.consequences and c.clauses
    assert len(c.cover_date) == 10 and c.cover_date[4] == "-"
    assert [o.kind for o in c.other_specs] == ["Other core specifications", "Test specifications",
                                               "O&M Specifications"]
    assert c.source_file.endswith(".docx")


def test_ran2_ntn_cr_values():
    c = cover_of("R2-2509476")
    assert c.cover_date == "2025-11-21"
    assert c.clauses == "5.5.4.15a, 6.3.2, 6.3.3"
    assert c.reason.startswith("In the current eventD2 configuration")
    assert c.consequences.startswith("It is not possible for UE to map")
    # The summary keeps its numbered list as separate lines ...
    assert c.summary.splitlines()[1].startswith("1. In clause 5.5.4.15a")
    # ... and the "Impact analysis" block is split off into its own field.
    assert "Impact analysis" not in c.summary
    assert c.impact_analysis.startswith("Impact analysis")
    assert "NR-NTN, Measurement" in c.impact_analysis
    core = c.other_specs[0]
    assert core.affected is True and core.refs == "TS/TR 38.306 CR 1397"
    assert c.other_specs[1].affected is False and c.other_specs[1].refs == ""


def test_ct1_cr_values():
    c = cover_of("C1-257789")
    assert c.summary == ('Clarifying that the capability bit "V2X" in the 5GMM capability IE is intended '
                         'for supporting "V2X over Uu".')
    assert c.clauses == "5.5.1.2.2, 5.5.1.3.2, 9.11.3.1"
    assert c.impact_analysis == ""                       # CT1 forms have none
    assert all(o.affected is False and o.refs == "" for o in c.other_specs)


def test_isolated_impact_wording_kept():
    c = cover_of("R2-2411241")
    assert "isolated impact with the previous version" in c.impact_analysis
    assert c.other_specs[0].refs == "TS 36.413 CR 1957"


def test_values_inside_word_content_controls_are_read():
    """R2-2509476 keeps spec/CR numbers in content controls that python-docx's cell.text skips."""
    import docx
    name, data = en.pick_word_file(zip_bytes("R2-2509476"))
    header = docx.Document(io.BytesIO(data)).element.body.findall(f".//{en.W}tbl")[0]
    row = [en._clean(en._cell_lines(tc)) for tc in header.findall(f"{en.W}tr")[3].findall(f"{en.W}tc")]
    assert "38.331" in row and "5618" in row


# ---- missing fields ---------------------------------------------------------------------------

def docx_without_rows(tdoc: str, labels: set[str]) -> bytes:
    """The TDoc's .docx with the cover-table rows whose first cell is in `labels` removed."""
    import docx
    _, data = en.pick_word_file(zip_bytes(tdoc), tdoc)
    d = docx.Document(io.BytesIO(data))
    tbl = en._cover_table(d.element.body)
    for tr in list(tbl.findall(f"{en.W}tr")):
        first = tr.findall(f"{en.W}tc")[0]
        if en._label(en._clean(en._cell_lines(first))) in labels:
            tbl.remove(tr)
    out = io.BytesIO()
    d.save(out)
    return out.getvalue()


def test_missing_field_stays_empty():
    c = en.parse_cover(docx_without_rows("R2-2509472", {"consequences if not approved", "clauses affected"}))
    assert c.consequences == "" and c.clauses == ""
    assert c.reason and c.summary and c.status == en.OK


def test_missing_reason_gives_partial():
    c = en.parse_cover(docx_without_rows("R1-2509715", {"reason for change"}))
    assert c.reason == "" and c.summary
    assert c.status == en.PARTIAL


def test_document_without_cover_sheet():
    import docx
    out = io.BytesIO()
    d = docx.Document()
    d.add_paragraph("Discussion paper, not a CR")
    d.save(out)
    with pytest.raises(en.CoverError) as e:
        en.parse_cover(out.getvalue())
    assert e.value.status == en.NOT_AVAILABLE


# ---- .doc files -------------------------------------------------------------------------------

def test_doc_without_libreoffice_is_not_available():
    with pytest.raises(en.CoverError) as e:
        en.read_cover((COVERS / "legacy_doc_R1-2509715.zip").read_bytes(), "R1-2509715", soffice=None)
    assert e.value.status == en.NOT_AVAILABLE
    assert "LibreOffice" in str(e.value)


@pytest.mark.skipif(en.find_soffice() is None, reason="LibreOffice not installed on this PC")
def test_doc_with_libreoffice_is_converted():
    c = en.read_cover((COVERS / "legacy_doc_R1-2509715.zip").read_bytes(), "R1-2509715",
                      soffice=en.find_soffice())
    ref = cover_of("R1-2509715")
    assert c.source_file.endswith(".doc")
    assert (c.reason, c.summary, c.clauses, c.cover_date) == (ref.reason, ref.summary, ref.clauses, ref.cover_date)


def test_zip_problems():
    with pytest.raises(en.CoverError):
        en.pick_word_file(b"PK not really a zip")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("R2-1.pdf", b"%PDF")
    with pytest.raises(en.CoverError) as e:
        en.pick_word_file(buf.getvalue())
    assert e.value.status == en.NOT_AVAILABLE and "R2-1.pdf" in str(e.value)


# ---- download: portal redirect page, cache, politeness --------------------------------------

class FakeResponse:
    def __init__(self, body: bytes):
        self.content = body
        self.text = body.decode("latin-1")

    def raise_for_status(self):
        pass


class FakeSession:
    """Plays the portal: DownloadTDoc.aspx -> saved redirect page, FTP URL -> saved zip."""
    def __init__(self):
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        if "DownloadTDoc.aspx" in url:
            return FakeResponse((COVERS / "redirect_R2-2509476.html").read_bytes())
        if url.endswith("/R2-2509476.zip"):
            return FakeResponse(zip_bytes("R2-2509476"))
        raise requests.ConnectionError("unexpected URL " + url)


def test_redirect_target_from_real_pages():
    assert en.redirect_target((COVERS / "redirect_C1-257789.html").read_text()) == \
        "https://www.3gpp.org/ftp/tsg_ct/WG1_mm-cc-sm_ex-CN1/TSGC1_158_Dallas/Docs/C1-257789.zip"


def test_download_follows_redirect_and_caches(cfg):
    s = FakeSession()
    dl = en.TDocDownloader(cfg, session=s)
    body = dl.get_zip("R2-2509476")
    assert body[:2] == b"PK"
    assert s.urls == ["https://portal.3gpp.org/ngppapp/DownloadTDoc.aspx?contributionUid=R2-2509476",
                      "https://www.3gpp.org/ftp/tsg_ran/WG2_RL2/TSGR2_132/Docs/R2-2509476.zip"]
    assert (cfg.cache_dir / "tdocs" / "R2-2509476.zip").exists()
    dl.get_zip("R2-2509476")
    assert len(s.urls) == 2                          # second time: from the cache, no request


def test_redirect_to_other_host_refused(cfg):
    class Evil(FakeSession):
        def get(self, url, timeout=None):
            return FakeResponse(b"<script>window.location.href='https://evil.example/x.zip';</script>")
    with pytest.raises(en.CoverError, match="unexpected host"):
        en.TDocDownloader(cfg, session=Evil()).get_zip("R2-2509476")


def test_bad_tdoc_number_never_hits_the_network(cfg):
    with pytest.raises(en.CoverError):
        en.TDocDownloader(cfg, session=FakeSession()).get_zip("../etc")


# ---- run level: storage, one broken document, digest, web page ------------------------------

def store_with_crs(cfg, tdocs: list[str]) -> list[tuple]:
    """A DB holding one fake CR row per TDoc; returns their keys."""
    recs = []
    for i, t in enumerate(tdocs):
        vals = {k: "" for k in RECORD_FIELDS}
        vals.update(spec="38.331", cr_no=str(9000 + i), rev="-", category="F", release="Rel-19",
                    title=f"CR for {t}", wg_doc=t)
        recs.append(CrRecord(**vals))
    with Store(cfg.db_path) as st:
        st.upsert(recs)
    return [r.key for r in recs]


class MapDownloader:
    """Returns saved zips by TDoc number; anything else fails like a dead server."""
    def get_zip(self, tdoc):
        if (COVERS / f"{tdoc}.zip").exists():
            return zip_bytes(tdoc)
        if tdoc == "R2-BROKEN":
            return b"PK\x03\x04 truncated"
        raise en.CoverError("download failed: ConnectionError: server down")


def test_one_broken_document_does_not_stop_the_others(cfg):
    keys = store_with_crs(cfg, ["R2-2509476", "R2-BROKEN", "R2-DOWN", "C1-257789"])
    with Store(cfg.db_path) as st:
        stats = en.enrich(st, cfg, keys, MapDownloader())
        rows = st.covers_by_key(keys)
        cover_date = st.db.execute("SELECT cover_date FROM cr WHERE cr_no='9000'").fetchone()[0]
    assert stats.ok == 2 and len(stats.problems) == 2
    assert rows[keys[0]]["status"] == "ok" and rows[keys[3]]["status"] == "ok"
    assert rows[keys[1]]["status"] == "error" and "broken zip" in rows[keys[1]]["error"]
    assert rows[keys[2]]["status"] == "error" and "server down" in rows[keys[2]]["error"]
    assert '"refs": "TS/TR 38.306 CR 1397"' in rows[keys[0]]["other_specs"]
    assert cover_date == "2025-11-21"                    # copied into cr.cover_date


def test_stored_covers_are_not_downloaded_again(cfg):
    keys = store_with_crs(cfg, ["R2-2509476", "R2-DOWN"])
    with Store(cfg.db_path) as st:
        en.enrich(st, cfg, keys, MapDownloader())
        again = en.enrich(st, cfg, keys, MapDownloader())
    assert again.skipped == 1          # the 'ok' one is kept
    assert again.attempted == 1        # the 'error' one is retried


def test_unexpected_exception_is_contained(cfg):
    keys = store_with_crs(cfg, ["R2-2509476"])

    class Boom:
        def get_zip(self, tdoc):
            raise RuntimeError("bug")
    with Store(cfg.db_path) as st:
        stats = en.enrich(st, cfg, keys, Boom())
        assert st.covers_by_key(keys)[keys[0]]["error"] == "RuntimeError: bug"
    assert len(stats.problems) == 1


def test_event_keys_only_new_and_revised():
    ev = [Event("38.331", "1", "-", "new"), Event("38.331", "1", "-", "new"),
          Event("38.331", "2", "1", "revised"), Event("38.331", "3", "-", "status_change", "wg", "", "agreed")]
    assert event_keys(ev) == [("38.331", "1", "-"), ("38.331", "2", "1")]


def test_digest_shows_cover_and_problems(cfg):
    keys = store_with_crs(cfg, ["R2-2509476", "R2-DOWN"])
    with Store(cfg.db_path) as st:
        run_id = st.start_run("run")
        st.add_events(run_id, [Event(*k, "new") for k in keys])
        st.finish_run(run_id, ["38.331"], [])
        en.enrich(st, cfg, keys, MapDownloader())
        html = write_digest(st, cfg, run_id).read_text(encoding="utf-8")
    assert "Cover sheets read for 1 of 2" in html
    assert "Reason for change" in html and "In the current eventD2 configuration" in html
    assert "Other core specifications: TS/TR 38.306 CR 1397" in html
    assert "dated 2025-11-21" in html
    assert "R2-DOWN" in html and "server down" in html


def test_weekly_run_with_cover_step(monkeypatch, cfg):
    """Offline week-2 run: the two new/revised CRs have no saved TDoc -> run finishes, reports it."""
    from cr_watcher import main as cli
    from conftest import WEEK2
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    cli.main(["--offline", str(FIXTURES), "backfill"])
    assert cli.main(["--offline", str(WEEK2), "run"]) == 0
    with Store(cfg.db_path) as st:
        rows = list(st.covers_by_key().values())
    assert len(rows) == 2 and all(r["status"] == "not available" for r in rows)
    html = (cfg.output_dir / "latest.html").read_text(encoding="utf-8")
    assert "Cover sheets not fully read (2)" in html and "no saved copy" in html


def test_cr_detail_page_shows_cover(cfg, tmp_path):
    from cr_watcher.web.app import create_app
    keys = store_with_crs(cfg, ["C1-257789"])
    with Store(cfg.db_path) as st:
        en.enrich(st, cfg, keys, MapDownloader())
    app = create_app(cfg, None, offline_sources=[], allow_live=False)
    app.testing = True
    html = app.test_client().get(f"/cr/38.331/{keys[0][1]}", base_url="http://127.0.0.1:8765").get_data(as_text=True)
    assert "Cover sheet" in html and "V2X over Uu" in html
    assert "5.5.1.2.2, 5.5.1.3.2, 9.11.3.1" in html and "dated 2025-11-05" in html


def test_detail_page_falls_back_to_older_revision(cfg):
    """Latest rev is TSG-only (no WG TDoc): show rev '-' cover sheet and say why."""
    from cr_watcher.web.app import create_app
    keys = store_with_crs(cfg, ["C1-257789"])
    vals = {k: "" for k in RECORD_FIELDS}
    vals.update(spec="38.331", cr_no=keys[0][1], rev="1", category="F", release="Rel-19", title="t",
                tsg_doc="CP-253211")
    with Store(cfg.db_path) as st:
        st.upsert([CrRecord(**vals)])
        stats = en.enrich(st, cfg, keys + [("38.331", keys[0][1], "1")], MapDownloader())
    assert "no WG TDoc listed" in stats.problems[0]
    app = create_app(cfg, None, offline_sources=[], allow_live=False)
    app.testing = True
    html = app.test_client().get(f"/cr/38.331/{keys[0][1]}", base_url="http://127.0.0.1:8765").get_data(as_text=True)
    assert "Rev 1 has no WG TDoc" in html and "V2X over Uu" in html


# ---- cases found in the first live check (100 newest CRs, 3 Dec 2026) ---------------------

def test_reason_without_label_cell():
    c = cover_of("C1-266667")
    assert c.status == en.OK
    assert c.reason.startswith("According to clauses 5.6.1.4.2 and 5.6.1.4.3")
    assert c.summary.startswith("Add a note explaining")
    assert c.clauses == "5.6.1.5"


def test_blank_form_is_partial_with_clear_note():
    c = cover_of("C1-266675")
    assert c.status == en.PARTIAL
    assert c.cover_date == "2026-11-20"
    assert c.missing_note() == "reason, summary, consequences left empty on the cover sheet by the author"
    # all three "other specs" rows exist but nothing is ticked
    assert [o.affected for o in c.other_specs] == [None, None, None]


def test_drm_encrypted_upload_is_not_available():
    with pytest.raises(en.CoverError) as e:
        cover_of("C1-266671")
    assert e.value.status == en.NOT_AVAILABLE and "DRM" in str(e.value)


def test_plus_in_ftp_name_tries_other_spellings(cfg):
    """Portal sent C1-266608 to '...C1-266608+.zip', which the server refused (403)."""
    assert en.redirect_candidates("https://www.3gpp.org/ftp/a+b/Docs/C1-1+.zip") == [
        "https://www.3gpp.org/ftp/a+b/Docs/C1-1+.zip",
        "https://www.3gpp.org/ftp/a+b/Docs/C1-1%2B.zip",
        "https://www.3gpp.org/ftp/a+b/Docs/C1-1.zip"]

    class Plus(FakeSession):
        def get(self, url, timeout=None):
            self.urls.append(url)
            if "DownloadTDoc.aspx" in url:
                return FakeResponse(b"<script>window.location.href='https://www.3gpp.org/ftp/D/C1-1+.zip';</script>")
            if url.endswith("%2B.zip"):
                return FakeResponse(zip_bytes("C1-257789"))
            r = FakeResponse(b"")
            r.raise_for_status = lambda: (_ for _ in ()).throw(requests.HTTPError("403 Forbidden"))
            return r
    s = Plus()
    assert en.TDocDownloader(cfg, session=s).get_zip("C1-1")[:2] == b"PK"
    assert s.urls[-2:] == ["https://www.3gpp.org/ftp/D/C1-1+.zip", "https://www.3gpp.org/ftp/D/C1-1%2B.zip"]


def test_reparse_uses_cache_only(cfg):
    from cr_watcher.service import reparse_covers
    keys = store_with_crs(cfg, ["C1-266667", "R2-NOCACHE"])
    (cfg.cache_dir / "tdocs").mkdir(parents=True)
    (cfg.cache_dir / "tdocs" / "C1-266667.zip").write_bytes(zip_bytes("C1-266667"))
    with Store(cfg.db_path) as st:     # as stored by the old parser
        st.save_cover(keys[0], "C1-266667", "partial", cover=en.CoverSheet(summary="x"))
        st.save_cover(keys[1], "R2-NOCACHE", "error", error="old")
    stats = reparse_covers(cfg)
    with Store(cfg.db_path) as st:
        rows = st.covers_by_key()
    assert stats.ok == 1 and stats.attempted == 1
    assert rows[keys[0]]["status"] == "ok" and rows[keys[0]]["reason"].startswith("According to")
    assert rows[keys[1]]["error"] == "old"            # no cached zip: left alone
