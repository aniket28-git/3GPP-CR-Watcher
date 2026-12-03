"""Compare today's CR list with what is stored and emit change events.

Events (plan's cr_event.event):
  new            a CR number never seen before for this spec
  revised        a new revision of a CR we already knew (e.g. rev 1 -> rev 2)
  status_change  WG or TSG status of a known revision changed
                 (e.g. TSG '' -> 'approved', WG 'postponed' -> 'agreed')

Rules worth knowing:
  * Rows that disappear from the portal produce no event (logged by caller).
  * When rev N+1 appears, the portal flips rev N's WG status to 'revised';
    that flip is dropped because the 'revised' event already says it.
  * A CR listed without a number is keyed "TBD:<wg_doc>". When the number
    appears later, the placeholder row is replaced silently (no 'new' event).

diff_spec() is a pure function (no DB, no network), so it is easy to test.
"""

from __future__ import annotations

from dataclasses import dataclass

from cr_watcher.parse import CrRecord

Key = tuple[str, str, str]  # a type alias, like `typedef` in C


@dataclass(frozen=True)
class Event:
    spec: str
    cr_no: str
    rev: str
    event: str                # 'new' | 'revised' | 'status_change'
    field: str | None = None  # 'wg' | 'tsg' for status_change
    old: str | None = None
    new: str | None = None


def _status_events(old: CrRecord, cur: CrRecord) -> list[Event]:
    out = []
    for fld, attr in (("wg", "wg_status"), ("tsg", "tsg_status")):
        before, after = getattr(old, attr), getattr(cur, attr)
        if before != after:
            out.append(Event(cur.spec, cur.cr_no, cur.rev, "status_change", fld, before, after))
    return out


def diff_spec(prev: dict[Key, CrRecord], curr: list[CrRecord]) -> tuple[list[Event], list[Key]]:
    """Return (events, keys_to_delete) for one spec.

    prev  - stored state for the spec, keyed by (spec, cr_no, rev)
    curr  - freshly parsed rows for the same spec
    keys_to_delete - placeholder rows superseded by a numbered CR
    """
    known_crs = {(k[0], k[1]) for k in prev}        # set of (spec, cr_no)
    placeholders = {r.wg_doc: k for k, r in prev.items() if r.is_placeholder and r.wg_doc}

    events: list[Event] = []
    to_delete: list[Key] = []
    new_this_run: set[tuple[str, str]] = set()

    # Process revisions in ascending order ("-" before "1" before "2") so a
    # brand-new CR gives one 'new' (first rev) followed by 'revised' events.
    # sorted(..., key=lambda r: ...) sorts by a computed key; lambda = inline function.
    for rec in sorted(curr, key=lambda r: (r.cr_no, r.rev_num)):
        cr = (rec.spec, rec.cr_no)
        old = prev.get(rec.key)                      # dict.get returns None if absent

        if old is not None:
            events += _status_events(old, rec)
        elif not rec.is_placeholder and rec.wg_doc in placeholders:
            # The CR got its number: same TDoc, previously stored as TBD:<wg_doc>.
            ph_key = placeholders[rec.wg_doc]
            to_delete.append(ph_key)
            events += _status_events(prev[ph_key], rec)
        elif cr in known_crs or cr in new_this_run:
            events.append(Event(rec.spec, rec.cr_no, rec.rev, "revised"))
        else:
            events.append(Event(rec.spec, rec.cr_no, rec.rev, "new"))
            new_this_run.add(cr)

    # Drop "WG status -> revised" on an old revision when this run already
    # reports the newer revision of the same CR.
    revised_crs = {(e.spec, e.cr_no) for e in events if e.event == "revised"}
    events = [
        e for e in events
        if not (e.event == "status_change" and e.field == "wg" and e.new == "revised"
                and (e.spec, e.cr_no) in revised_crs)
    ]
    return events, to_delete
