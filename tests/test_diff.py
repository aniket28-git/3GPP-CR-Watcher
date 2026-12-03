"""diff_spec() tests (M2): real week-1 pages vs. week-2 pages with known edits,
plus small synthetic cases for the edge rules."""

from dataclasses import replace

from cr_watcher.diff import Event, diff_spec
from cr_watcher.parse import CrRecord, parse_page

from conftest import SPECS, WEEK2, fixture_path


def snapshot(spec, folder=None):
    path = fixture_path(spec) if folder is None else fixture_path(spec, folder)
    return parse_page(path.read_text(encoding="utf-8")).records


def as_prev(records):
    return {r.key: r for r in records}


# ---- real fixtures: week 1 -> week 2 --------------------------------------------

def test_week2_38331_events():
    events, deleted = diff_spec(as_prev(snapshot("38.331")), snapshot("38.331", WEEK2))
    assert deleted == []
    # Compare as sets: the order of events does not matter for correctness.
    assert set(events) == {
        Event("38.331", "5950", "1", "status_change", "tsg", "", "approved"),
        Event("38.331", "5947", "4", "revised"),
        Event("38.331", "5951", "-", "new"),
    }
    # rev 3's WG 'agreed' -> 'revised' flip is suppressed (the 'revised' event covers it)


def test_week2_24501_events():
    events, _ = diff_spec(as_prev(snapshot("24.501")), snapshot("24.501", WEEK2))
    assert events == [Event("24.501", "7296", "1", "status_change", "wg", "postponed", "agreed")]
    # The removed row 7282 produces no event.


def test_unchanged_specs_give_no_events():
    for spec in SPECS:
        if spec in ("38.331", "24.501"):
            continue
        events, _ = diff_spec(as_prev(snapshot(spec)), snapshot(spec, WEEK2))
        assert events == [], spec


def test_same_snapshot_twice_gives_no_events():
    recs = snapshot("38.331")
    assert diff_spec(as_prev(recs), recs) == ([], [])


# ---- synthetic edge cases -------------------------------------------------------------

BASE = CrRecord(spec="38.331", cr_no="6000", rev="-", category="F", release="Rel-19",
                title="Test CR", wg_doc="R2-0001", wg_status="agreed")


def test_brand_new_cr_with_two_revisions():
    """First seen with rev - and rev 1 at once: one 'new' then one 'revised'."""
    r0 = replace(BASE, wg_status="revised")
    r1 = replace(BASE, rev="1", wg_doc="R2-0002")
    events, _ = diff_spec({}, [r1, r0])  # page order is newest first
    assert events == [Event("38.331", "6000", "-", "new"), Event("38.331", "6000", "1", "revised")]


def test_placeholder_gets_number_without_new_event():
    tbd = replace(BASE, cr_no="TBD:R2-0001", wg_status="")
    numbered = replace(BASE, wg_status="agreed")   # same wg_doc, now with CR 6000
    events, deleted = diff_spec(as_prev([tbd]), [numbered])
    assert deleted == [tbd.key]
    assert events == [Event("38.331", "6000", "-", "status_change", "wg", "", "agreed")]


def test_both_statuses_change():
    old = replace(BASE, tsg_status="")
    new = replace(BASE, wg_status="agreed", tsg_status="approved")
    events, _ = diff_spec(as_prev([replace(old, wg_status="endorsed")]), [new])
    assert {(e.field, e.old, e.new) for e in events} == {("wg", "endorsed", "agreed"), ("tsg", "", "approved")}


def test_title_change_alone_is_not_an_event():
    events, _ = diff_spec(as_prev([BASE]), [replace(BASE, title="Reworded title")])
    assert events == []
