"""Parser tests on real 3GPP portal pages saved in tests/fixtures (M1)."""

import re

import pytest

from cr_watcher.parse import ParseError, parse_page

from conftest import SPECS, fixture_path

VALID_CATEGORIES = {"A", "B", "C", "D", "E", "F"}


def kept_rows(html: str) -> int:
    """Each fixture's header comment says how many rows were kept: '6 of 200 rows kept'."""
    return int(re.search(r"(\d+) of \d+ rows kept", html).group(1))


# parametrize = run this test once per spec, each reported separately.
@pytest.mark.parametrize("spec", SPECS)
def test_every_fixture_parses(spec):
    html = fixture_path(spec).read_text(encoding="utf-8")
    page = parse_page(html, expected_spec=spec)

    assert len(page.records) == kept_rows(html)
    assert page.total_items > 0 and page.total_pages >= 1
    keys = [r.key for r in page.records]
    assert len(keys) == len(set(keys)), "duplicate (spec, cr_no, rev) on one page"
    for r in page.records:
        assert r.spec == spec
        assert r.cr_no.isdigit()
        assert r.rev == "-" or r.rev.isdigit()
        assert r.category in VALID_CATEGORIES
        assert re.fullmatch(r"Rel-\d+", r.release) and int(r.release[4:]) >= 18
        assert r.title and r.wg_doc and r.wg_status
        assert r.portal_cr_id.isdigit()


def test_known_row_24501():
    page = parse_page(fixture_path("24.501").read_text(encoding="utf-8"))
    assert (page.total_items, page.total_pages) == (5271, 27)
    r = page.records[0]
    assert r.key == ("24.501", "7297", "1")
    assert (r.category, r.release, r.from_ver) == ("B", "Rel-20", "20.1.0")
    assert r.title == "General section for MO-SMS2ERC configuration"
    assert (r.wg_doc, r.wg_status, r.wg_meeting) == ("C1-266746", "agreed", "CT1#164")
    assert r.wg_source == "Ericsson, Apple"
    assert (r.tsg_doc, r.tsg_meeting, r.tsg_status) == ("CP-263110", "CT#114", "")
    assert r.wi == "SMS2EC-CT"
    assert r.portal_cr_id == "618368"


def test_approved_row_has_new_version_36300():
    page = parse_page(fixture_path("36.300").read_text(encoding="utf-8"))
    r = next(r for r in page.records if r.key == ("36.300", "1454", "-"))
    assert (r.tsg_doc, r.tsg_status, r.to_ver) == ("RP-261434", "approved", "18.8.0")


def test_work_items_come_from_title_attribute():
    """The cell shows 'NR_newRAT-Core,...'; the full list is in title=''."""
    page = parse_page(fixture_path("38.300").read_text(encoding="utf-8"))
    r = next(r for r in page.records if r.key == ("38.300", "1216", "1"))
    assert r.wi == "NR_newRAT-Core, TEI16"


def test_leading_zeros_in_cr_number_are_kept():
    page = parse_page(fixture_path("38.322").read_text(encoding="utf-8"))
    assert page.records[0].cr_no == "0078"


def test_missing_cr_number_becomes_placeholder():
    html = fixture_path("38.331").read_text(encoding="utf-8")
    # Blank the CR # cell of the first row (the 4th <td>, "5950").
    html = html.replace('<td align="center">5950</td>', '<td align="center">&nbsp;</td>', 1)
    r = parse_page(html).records[0]
    assert r.cr_no == "TBD:R2-2609413" and r.is_placeholder


def test_renamed_column_fails_loudly():
    html = fixture_path("24.501").read_text(encoding="utf-8").replace(">CR status at TSG<", ">TSG decision<")
    with pytest.raises(ParseError, match="CR status at TSG"):
        parse_page(html)


def test_page_without_grid_fails_loudly():
    with pytest.raises(ParseError):
        parse_page("<html><body>Sorry, no informations about this document are available...</body></html>")


def test_wrong_spec_on_page_fails():
    with pytest.raises(ParseError):
        parse_page(fixture_path("24.501").read_text(encoding="utf-8"), expected_spec="24.301")
