"""Build tests/fixtures/week2/ from the real pages in tests/fixtures/ (one-off).

week2 = week1 plus exactly these known changes, used by test_diff.py, test_store.py
and the M2/M3 demo:

  38.331  CR 5950 rev 1   TSG status ''  -> 'approved' (new version 18.12.0)   -> status_change (tsg)
  38.331  CR 5947 rev 4   new revision (rev 3 becomes 'revised' at WG)          -> revised
  38.331  CR 5951 rev -   brand-new CR, category B                              -> new
  24.501  CR 7296 rev 1   WG status 'postponed' -> 'agreed'                      -> status_change (wg)
  24.501  CR 7282 rev -   row removed from the page                             -> (no event)

All other specs are copied unchanged. Run from the project root:
    python tools/make_week2_fixtures.py
"""

import copy
import re
import shutil
from pathlib import Path

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "tests" / "fixtures"
DST = SRC / "week2"

# Column positions on the portal page (0 = hidden checkbox, 1 = details icon)
CR, REV, CAT, TITLE, WG_DOC, WG_ST, TSG_ST, NEW_VER = 3, 4, 5, 8, 9, 10, 14, 17


def rows(soup):
    return soup.select("#rgCrList_GridData tr.rgRow, #rgCrList_GridData tr.rgAltRow")


def find(soup, cr, rev):
    for tr in rows(soup):
        tds = tr.find_all("td", recursive=False)
        if tds[CR].get_text(strip=True) == cr and tds[REV].get_text(strip=True) == rev:
            return tr
    raise KeyError((cr, rev))


def set_text(tr, col, text):
    td = tr.find_all("td", recursive=False)[col]
    td.clear()
    td.append(text)


def set_doc(tr, col, doc):
    """Replace the TDoc number inside a WG/TSG TDoc cell (link text + URLs)."""
    td = tr.find_all("td", recursive=False)[col]
    old = td.get_text(strip=True)
    new_html = str(td).replace(old, doc)
    td.replace_with(BeautifulSoup(new_html, "html.parser").td)


def set_cr_id(tr, new_id):
    img = tr.find("img", id="imgViewWorkItems")
    img["onclick"] = re.sub(r"CrId=\d+", f"CrId={new_id}", img["onclick"])


def main():
    DST.mkdir(exist_ok=True)
    for f in SRC.glob("portal_*.html"):
        shutil.copyfile(f, DST / f.name)

    # ---- 38.331 -----------------------------------------------------------
    p = DST / "portal_38331_rel18plus_p0.html"
    soup = BeautifulSoup(p.read_text(encoding="utf-8"), "html.parser")

    r5950 = find(soup, "5950", "1")
    set_text(r5950, TSG_ST, "approved")
    set_text(r5950, NEW_VER, "18.12.0")

    r5947_3 = find(soup, "5947", "3")
    r5947_4 = copy.copy(r5947_3)             # bs4 Tag copy = deep copy of the row
    set_text(r5947_4, REV, "4")
    set_doc(r5947_4, WG_DOC, "R2-2609999")
    set_cr_id(r5947_4, "999001")
    set_text(r5947_3, WG_ST, "revised")
    r5947_3.insert_before(r5947_4)

    r5946 = find(soup, "5946", "-")
    r5951 = copy.copy(r5946)
    set_text(r5951, CR, "5951")
    set_text(r5951, CAT, "B")
    set_text(r5951, TITLE, "Introduction of NR NTN enhancements (week-2 test row)")
    set_text(r5951, WG_ST, "agreed")
    set_doc(r5951, WG_DOC, "R2-2609998")
    set_cr_id(r5951, "999002")
    rows(soup)[0].insert_before(r5951)

    p.write_text(str(soup).replace("rows kept", "rows kept; WEEK-2 TEST EDITS, see tools/make_week2_fixtures.py"),
                 encoding="utf-8")

    # ---- 24.501 -----------------------------------------------------------
    p = DST / "portal_24501_rel18plus_p0.html"
    soup = BeautifulSoup(p.read_text(encoding="utf-8"), "html.parser")
    set_text(find(soup, "7296", "1"), WG_ST, "agreed")
    find(soup, "7282", "-").decompose()      # remove the row
    p.write_text(str(soup).replace("rows kept", "rows kept; WEEK-2 TEST EDITS, see tools/make_week2_fixtures.py"),
                 encoding="utf-8")
    print(f"week2 fixtures written to {DST}")


if __name__ == "__main__":
    main()
