"""Phase 12.9: release readiness - which 3GPP changes each SW release still has to carry.

A lead who decides "Needs implementation" types the target SW release as the decision's
detail (e.g. "R25.1"). This module groups those CRs by that release and tracks each one:

  done     - the CR's current decision is "Already implemented"
  dropped  - it was later decided "Not applicable"
  open     - still to do (Needs implementation, Monitor, reopened by a new revision, ...)
  overdue  - open, and the release's due date (config.yaml `sw_releases`) has passed

It also lists the compliance gap the other way round: CRs already **approved at a TSG
plenary** that nobody has decided yet.

Python idiom: dict.setdefault(k, []).append(x) builds "group by" lists in one line.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from cr_watcher.queue import collect

NO_RELEASE = "No target release given"


def _due(text: str) -> Optional[date]:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def compute(store, cfg, owners, today: Optional[date] = None) -> dict:
    today = today or date.today()
    items = collect(store, owners) if owners else []
    groups: dict[str, list[dict]] = {}
    for it in items:
        wanted = [d for d in it.decisions if d["decision"] == "Needs implementation"]
        if not wanted:
            continue
        target = (wanted[-1]["detail"] or "").strip() or NO_RELEASE
        current = it.state["decision"]
        if current is not None and current["decision"] == "Already implemented":
            status = "done"
        elif current is not None and current["decision"] == "Not applicable":
            status = "dropped"
        else:
            status = "open"
        groups.setdefault(target, []).append({
            "item": it, "status": status, "planned": wanted[-1],
            "current": current, "state": it.state["status"],
            "approved": (it.cr.get("tsg_status") or "").lower() == "approved",
        })

    configured = list(cfg.sw_releases)
    order = configured + sorted(k for k in groups if k not in cfg.sw_releases and k != NO_RELEASE)
    if NO_RELEASE in groups:
        order.append(NO_RELEASE)
    releases = []
    for name in order:
        rows = groups.get(name, [])
        due = _due(cfg.sw_releases.get(name, ""))
        late = due is not None and due < today
        for r in rows:
            r["overdue"] = late and r["status"] == "open"
        rows.sort(key=lambda r: ({"open": 0, "done": 1, "dropped": 2}[r["status"]], not r["overdue"], r["item"].owner,
                                 r["item"].key))
        n = {s: sum(1 for r in rows if r["status"] == s) for s in ("open", "done", "dropped")}
        active = n["open"] + n["done"]
        releases.append({
            "name": name, "due": due, "days_left": (due - today).days if due else None, "late": late,
            "rows": rows, "counts": n, "overdue": sum(1 for r in rows if r["overdue"]),
            "pct": round(100 * n["done"] / active) if active else None, "configured": name in cfg.sw_releases,
        })

    gap = [it for it in items if it.to_decide and (it.cr.get("tsg_status") or "").lower() == "approved"]
    gap.sort(key=lambda it: (it.owner, it.key))
    return {"releases": releases, "gap": gap, "today": today,
            "totals": {"planned": sum(len(r["rows"]) for r in releases),
                       "open": sum(r["counts"]["open"] for r in releases),
                       "overdue": sum(r["overdue"] for r in releases)}}
