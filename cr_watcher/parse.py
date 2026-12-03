"""Parse one 3GPP portal CR-list page into CrRecord objects.

Source page (one per spec / release filter / page index):
    https://portal.3gpp.org/ChangeRequests.aspx?q=1&specnumber=38.331&release=193,194,195,196&pageindex=0

It is an ASP.NET "RadGrid": a header table (#rgCrList_GridHeader) holding the
column titles and a data table (#rgCrList_GridData) with one <tr> per CR
revision (= one WG TDoc). Columns are located by their *header text*, not by
position, so a reordered column still parses and a renamed/missing column
fails loudly with ParseError instead of silently mis-filling fields.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields

from bs4 import BeautifulSoup, Tag


class ParseError(RuntimeError):
    """The page does not look like the CR list we know (layout changed?)."""


# Header text on the portal  ->  CrRecord field name.
# These are the 18 named columns seen on every watchlist spec in M1.
HEADER_TO_FIELD: dict[str, str] = {
    "Spec #": "spec",
    "CR #": "cr_no",
    "Revision #": "rev",
    "CR Cat": "category",
    "Impacted Version": "from_ver",
    "Target Release": "release",
    "Title": "title",
    "WG TDoc #": "wg_doc",
    "CR status at WG": "wg_status",
    "WG meeting ref": "wg_meeting",
    "WG Source information": "wg_source",
    "TSG TDoc #": "tsg_doc",
    "CR status at TSG": "tsg_status",
    "TSG meeting ref": "tsg_meeting",
    "TSG Source information": "tsg_source",
    "New Version": "to_ver",
    "Work Items": "wi",
    "Remarks": "remarks",
}
# Columns we cannot work without; the rest are nice-to-have.
REQUIRED_HEADERS = ["Spec #", "CR #", "Revision #", "CR Cat", "Target Release", "Title",
                    "WG TDoc #", "CR status at WG", "CR status at TSG"]

# A CR that has not been given a number yet (shows an empty "CR #") is keyed
# by its WG TDoc instead, e.g. "TBD:R2-2609015", until the number appears.
PLACEHOLDER_PREFIX = "TBD:"

_CR_ID_RE = re.compile(r"CrId=(\d+)")
_INFO_RE = re.compile(r"(\d+)\s+items?\s+in\s+(\d+)\s+pages?", re.I)


@dataclass(frozen=True)  # frozen = immutable, like a const struct; also makes it hashable
class CrRecord:
    """One row of the CR list = one revision of one CR."""

    spec: str
    cr_no: str
    rev: str            # "-" for the first revision, then "1", "2", ...
    category: str = ""  # A, B, C, D, E, F
    release: str = ""   # e.g. "Rel-19"
    from_ver: str = ""  # spec version the CR is written against
    to_ver: str = ""    # spec version the CR created (once approved)
    title: str = ""
    wg_doc: str = ""    # e.g. R2-2609413
    wg_status: str = ""
    wg_meeting: str = ""
    wg_source: str = ""
    tsg_doc: str = ""   # e.g. RP-262543
    tsg_status: str = ""
    tsg_meeting: str = ""
    tsg_source: str = ""
    wi: str = ""        # work item code(s)
    remarks: str = ""
    portal_cr_id: str = ""  # internal portal id, used for the "CR details" link

    # A @property is a method you read like a field: rec.key, not rec.key().
    @property
    def key(self) -> tuple[str, str, str]:
        """Primary key used everywhere: (spec, cr_no, rev), as in the plan."""
        return (self.spec, self.cr_no, self.rev)

    @property
    def is_placeholder(self) -> bool:
        return self.cr_no.startswith(PLACEHOLDER_PREFIX)

    @property
    def rev_num(self) -> int:
        """Revision as a number for sorting: "-" -> 0, "2" -> 2."""
        return int(self.rev) if self.rev.isdigit() else 0


# Tuple of all field names, handy for SQL column lists.
# (This is a "generator expression" inside tuple(): a compact for-loop.)
RECORD_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(CrRecord))


@dataclass
class PageResult:
    records: list[CrRecord] = field(default_factory=list)
    total_items: int = 0   # "5271 items in 27 pages" -> 5271
    total_pages: int = 0   # ... -> 27


def _clean(text: str) -> str:
    """Collapse whitespace and drop &nbsp; so ' agreed\\xa0 ' -> 'agreed'."""
    return " ".join(text.replace("\xa0", " ").split())


def _cell_value(td: Tag, fld: str) -> str:
    if fld == "wi":
        # The Work Items cell is truncated on screen ("NR_newRAT-Core,...");
        # the full list is in the title attribute.
        title = td.get("title")
        if title:
            return _clean(str(title))
    return _clean(td.get_text(" "))


def parse_page(html: str, expected_spec: str | None = None) -> PageResult:
    """Parse one page. Raises ParseError if the grid is missing or changed."""
    soup = BeautifulSoup(html, "html.parser")

    header = soup.select_one("#rgCrList_GridHeader")
    data = soup.select_one("#rgCrList_GridData")
    if header is None or data is None:
        raise ParseError("CR grid (#rgCrList) not found - portal layout changed or error page")

    # Map header text -> column index.  enumerate() yields (index, item) pairs.
    headers = [_clean(th.get_text(" ")) for th in header.select("thead th")]
    col: dict[str, int] = {h: i for i, h in enumerate(headers) if h}
    missing = [h for h in REQUIRED_HEADERS if h not in col]
    if missing:
        raise ParseError(f"CR grid columns missing: {missing}; found {headers}")

    result = PageResult()

    info = soup.select_one(".rgInfoPart")
    m = _INFO_RE.search(info.get_text(" ") if info else "")
    if m:
        result.total_items, result.total_pages = int(m.group(1)), int(m.group(2))

    rows = data.select("tr.rgRow, tr.rgAltRow")
    for tr in rows:
        tds = tr.find_all("td", recursive=False)  # only direct children
        if len(tds) < len(headers):
            continue  # e.g. the "No records to display." row

        values: dict[str, str] = {}
        for header_text, fld in HEADER_TO_FIELD.items():
            idx = col.get(header_text)
            values[fld] = _cell_value(tds[idx], fld) if idx is not None else ""

        # Portal-internal CR id lives in the onclick of the "See details" icon.
        m_id = _CR_ID_RE.search(str(tr))
        values["portal_cr_id"] = m_id.group(1) if m_id else ""

        if not values["cr_no"]:
            values["cr_no"] = PLACEHOLDER_PREFIX + values["wg_doc"]
        values["rev"] = values["rev"] or "-"

        if expected_spec and values["spec"] != expected_spec:
            raise ParseError(f"row for spec {values['spec']} on the page for {expected_spec}")

        # **values unpacks the dict into keyword arguments: CrRecord(spec=..., cr_no=..., ...)
        result.records.append(CrRecord(**values))

    if rows and not result.total_pages:
        result.total_items, result.total_pages = len(result.records), 1
    return result
