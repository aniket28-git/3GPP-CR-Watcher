"""Phase 10: the per-lead work list, shared by "My queue", the emails and the overview.

One QueueItem per CR (not per revision): the newest revision that has a routing row.
Everything is loaded with a handful of whole-table queries, then joined in Python
(dicts keyed by (spec, cr_no, rev)), which is fast enough for tens of thousands of rows.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

from cr_watcher import decisions as dec
from cr_watcher.report import cover_view
from cr_watcher.routing import Owners, effective_route
from cr_watcher.summarize import UE_LAYERS, effective

LEVELS = ["High", "Medium", "Low", "None"]
# Sort order in queues and emails: unrated CRs (no AI yet) sit between Medium and Low,
# so they are not buried.
LEVEL_RANK = {"High": 0, "Medium": 1, "": 2, "Low": 3, "None": 4}


def impact_level(ai_view: Optional[dict]) -> str:
    """Highest layer rating after lead corrections; "" when there is no AI result."""
    if not ai_view or not (ai_view.get("status") == "ok" or ai_view.get("overrides")):
        return ""
    ratings = [ai_view["impact"][layer]["rating"] for layer in UE_LAYERS]
    for lvl in LEVELS:
        if lvl in ratings:
            return lvl
    return ""


@dataclass
class QueueItem:
    key: tuple[str, str, str]
    cr: dict
    route: dict
    ai: Optional[dict]
    cover: Optional[dict]
    tags: dict
    level: str
    state: dict                       # decisions.state(): status decided | revisit | reopened | open
    decisions: list = field(default_factory=list)

    @property
    def owner(self) -> str:
        return self.route["owner"]

    @property
    def prefiltered(self) -> bool:
        return self.route["prefiltered"] and self.state["status"] != "decided"

    @property
    def to_decide(self) -> bool:
        return self.state["status"] != "decided" and not self.route["prefiltered"]

    @property
    def label(self) -> str:
        return f"{self.key[0]} CR {self.key[1]} rev {self.key[2]}"

    @property
    def sort_key(self) -> tuple:
        # impact, then approved at plenary first, then newest first
        approved = 0 if (self.cr.get("tsg_status") or "").lower() == "approved" else 1
        return (LEVEL_RANK.get(self.level, 2), approved, -(int(self.key[1]) if self.key[1].isdigit() else 0))


def collect(store, owners: Optional[Owners], keys: Optional[set] = None) -> list[QueueItem]:
    """Every routed CR (newest routed revision), optionally only those whose key is in `keys`."""
    routes = store.routes_by_key()
    latest: dict[tuple[str, str], tuple] = {}
    for k in routes:
        cr_id = (k[0], k[1])
        if cr_id not in latest or dec.rev_order(k[2]) > dec.rev_order(latest[cr_id][2]):
            latest[cr_id] = k
    wanted = [k for k in latest.values() if keys is None or k in keys]
    if not wanted:
        return []
    crs, covers, tags = store.crs_by_key(wanted), store.covers_by_key(wanted), store.tags_by_key(wanted)
    ai_rows, ai_over = store.ai_by_key(wanted), store.overrides_by_key(wanted)
    all_over: dict = defaultdict(list)
    for r in store.db.execute("SELECT * FROM cr_override ORDER BY id"):
        all_over[(r["spec"], r["cr_no"])].append(r)
    all_dec: dict = defaultdict(list)
    for r in store.db.execute("SELECT * FROM cr_decision ORDER BY id"):
        all_dec[(r["spec"], r["cr_no"])].append(r)

    items = []
    for k in wanted:
        if k not in crs:
            continue
        rv = effective_route(routes[k], all_over[(k[0], k[1])], owners)
        ai = effective(ai_rows.get(k), ai_over.get(k, []))
        ds = all_dec[(k[0], k[1])]
        items.append(QueueItem(key=k, cr=dict(crs[k]), route=rv, ai=ai, cover=cover_view(covers.get(k)),
                               tags=tags.get(k, {"generation": [], "layer": [], "feature": []}),
                               level=impact_level(ai), state=dec.state(k[2], ds), decisions=ds))
    items.sort(key=lambda i: i.sort_key)
    return items


def team_overview(items: list[QueueItem], owners: Optional[Owners]) -> list[dict]:
    """Open items per team, for the dashboard and the tool owner's email."""
    out = []
    modules = list(owners.modules) if owners else sorted({i.owner for i in items})
    for m in modules:
        mine = [i for i in items if i.owner == m]
        out.append({
            "module": m, "lead": owners.lead(m) if owners else m,
            "to_decide": sum(i.to_decide for i in mine),
            "high": sum(i.to_decide and i.level == "High" for i in mine),
            "reopened": sum(i.state["status"] == "reopened" for i in mine),
            "revisit": sum(i.state["status"] == "revisit" for i in mine),
            "prefiltered": sum(i.prefiltered for i in mine),
            "decided_week": sum(1 for i in mine if i.state["decision"] is not None
                                and dec.is_recent(i.state["decision"]["decided_at"])),
            "total": len(mine),
        })
    return [o for o in out if o["total"]]
