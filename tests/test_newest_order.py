"""Phase 12.2: "newest first" must be fair across working groups.

Before this fix, TDoc numbers were compared as text, so every CT1 number (6 digits,
C1-266796) sorted above every RAN number (7 digits, R2-2609555) and the maintenance
steps only ever picked CT1 CRs.
"""

import cr_watcher.service as service
from cr_watcher.fetch import Fetcher
from cr_watcher.parse import CrRecord
from cr_watcher.store import Store


def rec(spec, cr_no, rev, wg_doc, meeting):
    return CrRecord(spec=spec, cr_no=cr_no, rev=rev, wg_doc=wg_doc, wg_meeting=meeting, title=f"{spec} {cr_no}")


ROWS = [
    rec("24.501", "7300", "-", "C1-266796", "CT1#164"),
    rec("24.501", "7300", "1", "C1-266799", "CT1#164"),   # newer revision of the same CR
    rec("24.501", "7301", "-", "C1-266790", "CT1#164"),
    rec("24.301", "4760", "-", "C1-266700", "CT1#164"),
    rec("38.331", "5618", "-", "R2-2609555", "RAN2#136"),
    rec("38.331", "5619", "-", "R2-2609000", "RAN2#136"),
    rec("38.213", "0801", "-", "R1-2611079", "RAN1#123"),
]


def stored(cfg):
    with Store(cfg.db_path) as st:
        st.upsert(ROWS)


def test_newest_first_interleaves_groups(cfg):
    stored(cfg)
    with Store(cfg.db_path) as st:
        docs = [r[0] for r in st.db.execute(
            f"SELECT wg_doc FROM cr WHERE wg_doc <> '' ORDER BY {service.newest_first('wg_doc')}")]
    # newest of each group first (by number within the group), then the second newest of each ...
    assert docs[:3] == ["R1-2611079", "R2-2609555", "C1-266799"]
    assert docs.index("R2-2609000") < docs.index("C1-266700")      # RAN2's 2nd before CT1's 3rd


def test_limit_three_reaches_every_group(cfg):
    stored(cfg)
    with Store(cfg.db_path) as st:
        groups = {r[0][:2] for r in st.db.execute(
            f"SELECT wg_doc FROM cr ORDER BY {service.newest_first('wg_doc')} LIMIT 3")}
    assert groups == {"C1", "R2", "R1"}


def test_discussions_limit_counts_crs_not_revisions(cfg, monkeypatch):
    stored(cfg)
    picked = {}

    def fake_discuss(st, cfg_, keys, source, client, force=False):
        picked["keys"] = keys
        return None

    monkeypatch.setattr(service, "discuss", fake_discuss)
    service.discussions_stored(cfg, Fetcher(cfg, offline_dir=cfg.cache_dir), limit=4, use_ai=False)
    keys = picked["keys"]
    assert len(keys) == 4 and len({k[:2] for k in keys}) == 4        # 4 different CRs
    assert {k[0] for k in keys} >= {"38.331", "38.213", "24.501"}     # RAN1, RAN2 and CT1 all included
