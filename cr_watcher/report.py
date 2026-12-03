"""Render one run's events as a self-contained HTML digest (Jinja2).

Output: reports/cr-digest-<date>-run<id>.html, plus reports/latest.html.
The page has no external CSS/JS, so it can be mailed or put on a share as-is.
"""

from __future__ import annotations

import shutil
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from cr_watcher import __version__
from cr_watcher.config import Config
from cr_watcher.fetch import build_url
from cr_watcher.store import Store

TEMPLATE_DIR = Path(__file__).parent / "templates"
EVENT_ORDER = {"new": 0, "revised": 1, "status_change": 2}

# Link helpers (portal URL patterns seen on the CR list page in M1)
TDOC_VIEW = "https://portal.3gpp.org/ngppapp/CreateTdoc.aspx?mode=view&contributionUid={}"
TDOC_DOWNLOAD = "https://portal.3gpp.org/ngppapp/DownloadTDoc.aspx?contributionUid={}"
CR_DETAILS = "https://portal.3gpp.org/desktopmodules/CRs/CrDetails.aspx?CrId={}"


def _status_class(status: str) -> str:
    """CSS class for a status word, used to colour badges."""
    s = (status or "").lower()
    if s in ("approved", "agreed", "endorsed"):
        return "ok"
    if s in ("withdrawn", "not pursued", "rejected", "not treated", "merged"):
        return "dead"
    if s in ("postponed", "revised", "noted"):
        return "hold"
    return "neutral"


def build_context(store: Store, cfg: Config, run_id: int) -> dict:
    run = store.get_run(run_id)
    if run is None:
        raise ValueError(f"run {run_id} not found")
    prev = store.previous_run(run_id)

    cat_rank = {c: i for i, c in enumerate(cfg.categories_first)}

    # defaultdict(list): a dict that creates an empty list the first time a key is used.
    by_spec: dict[str, list[dict]] = defaultdict(list)
    counts: dict[str, dict[str, int]] = defaultdict(lambda: {"new": 0, "revised": 0, "status_change": 0})

    for row in store.events_for_run(run_id):
        r = dict(row)  # sqlite3.Row -> plain dict for the template
        r["cr_label"] = "(no CR # yet)" if r["cr_no"].startswith("TBD:") else r["cr_no"]
        r["wg_link"] = TDOC_VIEW.format(r["wg_doc"]) if r["wg_doc"] else None
        r["wg_dl"] = TDOC_DOWNLOAD.format(r["wg_doc"]) if r["wg_doc"] else None
        r["tsg_link"] = TDOC_VIEW.format(r["tsg_doc"]) if r["tsg_doc"] else None
        r["tsg_dl"] = TDOC_DOWNLOAD.format(r["tsg_doc"]) if r["tsg_doc"] else None
        r["cr_link"] = CR_DETAILS.format(r["portal_cr_id"]) if r["portal_cr_id"] else None
        r["wg_class"] = _status_class(r["wg_status"])
        r["tsg_class"] = _status_class(r["tsg_status"])
        r["new_class"] = _status_class(r["new_status"] or "")
        r["cat_first"] = r["category"] in cat_rank
        by_spec[r["spec"]].append(r)
        counts[r["spec"]][r["event"]] += 1

    sections = []
    # Specs in config order first, then any others that had events.
    for spec in cfg.specs + sorted(set(by_spec) - set(cfg.specs)):
        rows = by_spec.get(spec, [])
        rows.sort(key=lambda r: (
            cat_rank.get(r["category"], len(cat_rank)),       # F, B, C first
            EVENT_ORDER[r["event"]],
            -int(r["cr_no"]) if r["cr_no"].isdigit() else 0,  # newest CR first
            r["rev"],
        ))
        sections.append({
            "spec": spec,
            "rows": rows,
            "counts": counts[spec],
            "portal_url": build_url(spec, cfg.release_ids, 0),
        })

    totals = {k: sum(c[k] for c in counts.values()) for k in ("new", "revised", "status_change")}
    started = datetime.fromisoformat(run["started_at"]).astimezone()
    since = datetime.fromisoformat(prev["started_at"]).astimezone() if prev else None
    return {
        "run": dict(run),
        "run_date": started.strftime("%d %b %Y"),
        "since": since.strftime("%d %b %Y") if since else None,
        "sections": sections,
        "totals": totals,
        "errors": (run["errors"] or "").splitlines(),
        "releases": f"Rel-{cfg.min_release}+",
        "categories_first": cfg.categories_first,
        "version": __version__,
    }


def render(context: dict) -> str:
    env = Environment(loader=FileSystemLoader(TEMPLATE_DIR),
                      autoescape=select_autoescape(["html", "j2"]))  # escapes <, & in titles
    return env.get_template("digest.html.j2").render(**context)


def write_digest(store: Store, cfg: Config, run_id: int) -> Path:
    ctx = build_context(store, cfg, run_id)
    html = render(ctx)
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    day = datetime.fromisoformat(ctx["run"]["started_at"]).astimezone().strftime("%Y-%m-%d")
    out = cfg.output_dir / f"cr-digest-{day}-run{run_id}.html"
    out.write_text(html, encoding="utf-8")
    shutil.copyfile(out, cfg.output_dir / "latest.html")
    return out
