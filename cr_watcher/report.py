"""Render one run's events as a self-contained HTML digest (Jinja2).

Output: reports/cr-digest-<date>-run<id>.html, plus reports/latest.html.
The page has no external CSS/JS, so it can be mailed or put on a share as-is.
"""

from __future__ import annotations

import json
import shutil
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from cr_watcher import __version__
from cr_watcher.config import Config
from cr_watcher.fetch import build_url
from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.store import Store
from cr_watcher.routing import RoutingError, effective_route, load_owners
from cr_watcher.summarize import effective
from cr_watcher.tags import GENERATIONS, LAYERS, TagRules, bundles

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


def cover_view(row) -> dict | None:
    """A cr_cover row as a dict for the templates (other_specs decoded from JSON)."""
    if row is None:
        return None
    c = dict(row)
    try:
        c["other_specs"] = json.loads(c["other_specs"] or "[]")
    except ValueError:
        c["other_specs"] = []
    # Only the boxes ticked "Y" matter to a reader; refs may be empty if none were listed.
    c["other_affected"] = [o for o in c["other_specs"] if o.get("affected")]
    c["readable"] = c["status"] in ("ok", "partial")
    return c


def build_context(store: Store, cfg: Config, run_id: int) -> dict:
    run = store.get_run(run_id)
    if run is None:
        raise ValueError(f"run {run_id} not found")
    prev = store.previous_run(run_id)

    cat_rank = {c: i for i, c in enumerate(cfg.categories_first)}
    event_rows = [dict(r) for r in store.events_for_run(run_id)]
    tags = store.tags_by_key([(r["spec"], r["cr_no"], r["rev"]) for r in event_rows])
    covers = store.covers_by_key([(r["spec"], r["cr_no"], r["rev"]) for r in event_rows])
    cover_rows: dict = {}   # one entry per new/revised CR revision, for the summary box
    ai_rows = store.ai_by_key([(r["spec"], r["cr_no"], r["rev"]) for r in event_rows])
    overrides = store.overrides_by_key([(r["spec"], r["cr_no"], r["rev"]) for r in event_rows])
    routes = store.routes_by_key([(r["spec"], r["cr_no"], r["rev"]) for r in event_rows])
    try:
        owners = load_owners(cfg.owners_file)
    except RoutingError:
        owners = None                     # routing not set up: rows simply show no owner
    empty = {"generation": [], "layer": [], "feature": []}

    # defaultdict(list): a dict that creates an empty list the first time a key is used.
    by_spec: dict[str, list[dict]] = defaultdict(list)
    counts: dict[str, dict[str, int]] = defaultdict(lambda: {"new": 0, "revised": 0, "status_change": 0})

    for r in event_rows:
        t = tags.get((r["spec"], r["cr_no"], r["rev"]), empty)
        r["gens"], r["layers"], r["features"] = t["generation"], t["layer"], t["feature"]
        # data-* attributes for the filter bar ("|" separated, read by the page's script)
        r["f_gen"], r["f_layer"], r["f_feat"] = "|".join(r["gens"]), "|".join(r["layers"]), "|".join(r["features"])
        r["anchor"] = f"cr-{r['spec']}-{r['cr_no']}-{r['rev']}".replace(".", "").replace(":", "-")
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
        # Phase 7: cover sheet under new CRs and new revisions (not under status changes)
        key = (r["spec"], r["cr_no"], r["rev"])
        r["cover"] = cover_view(covers.get(key)) if r["event"] in ("new", "revised") else None
        # Phase 8: AI view (lead overrides applied) - only where an AI row or override exists
        r["ai"] = effective(ai_rows.get(key), overrides.get(key, [])) if r["event"] in ("new", "revised") else None
        # Phase 9: owner / notify / pre-filter (lead reassignments of any revision applied)
        r["route"] = (effective_route(routes[key], store.cr_overrides(r["spec"], r["cr_no"]), owners)
                      if key in routes else None)
        if r["event"] in ("new", "revised"):
            cover_rows[key] = (r, r["cover"])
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

    # Feature bundles among this run's changed CRs (one entry per CR revision)
    recs, anchors = [], {}
    for r in event_rows:
        rec = CrRecord(**{k: (r[k] or "") for k in RECORD_FIELDS})
        if rec.key not in anchors:
            anchors[rec.key] = r["anchor"]
            recs.append(rec)
    run_bundles = [
        {**b, "items": [{"label": f"{x.spec} CR {x.cr_no} rev {x.rev}", "title": x.title,
                         "anchor": anchors[x.key]} for x in b["records"]],
         "spec_list": ", ".join(f"{sp} ×{n}" for sp, n in sorted(b["specs"].items()))}
        for b in bundles(recs, TagRules(cfg.tag_rules))
    ]
    present = {k: set() for k in ("gen", "layer", "feat")}
    for r in event_rows:
        present["gen"].update(r["gens"]); present["layer"].update(r["layers"]); present["feat"].update(r["features"])
    filters = {
        "gen": [g for g in GENERATIONS if g in present["gen"]],
        "layer": [l for l in LAYERS if l in present["layer"]],
        "feat": sorted(present["feat"]),
    }
    # Cover-sheet box: how many were read, and why the others were not.
    routed = [r for r in event_rows if r["route"]]
    route_stats = {"routed": len(routed), "prefiltered": sum(1 for r in routed if r["route"]["prefiltered"])}
    cover_problems = []
    for (r, c) in cover_rows.values():
        if c is None:
            why = "not read (cover-sheet step off, or run stopped before it)"
        elif c["status"] == "ok":
            continue
        elif c["status"] == "partial":
            empty = [n for n in ("reason", "summary", "consequences") if not c[n]]
            why = "partial – " + ", ".join(empty) + " left empty on the cover sheet by the author"
        else:
            why = f"{c['status']} – {c['error'] or 'no reason recorded'}"
        cover_problems.append({"label": f"{r['spec']} CR {r['cr_label']} rev {r['rev']}",
                               "anchor": r["anchor"], "wg_doc": r["wg_doc"], "why": why})
    cover_stats = {"total": len(cover_rows),
                   "ok": sum(1 for _, c in cover_rows.values() if c and c["status"] == "ok"),
                   "ai": sum(1 for r, _ in cover_rows.values() if r["ai"] and r["ai"]["status"] == "ok"),
                   "ai_failed": sum(1 for r, _ in cover_rows.values() if r["ai"] and r["ai"]["status"] != "ok")}

    # Phase 11: the weekly overview at the top (same block as the web page and owner email)
    from cr_watcher.narrative import overview, render_section
    ov = overview(store, cfg, run_id) if run["kind"] == "run" else None
    overview_html = render_section(ov, cfg.mail_opt("base_url"), show_bundles=False) if ov and ov["headline"]["crs"] else ""

    started = datetime.fromisoformat(run["started_at"]).astimezone()
    since = datetime.fromisoformat(prev["started_at"]).astimezone() if prev else None
    return {
        "run": dict(run),
        "run_date": started.strftime("%d %b %Y"),
        "since": since.strftime("%d %b %Y") if since else None,
        "sections": sections,
        "totals": totals,
        "bundles": run_bundles,
        "cover_problems": cover_problems,
        "cover_stats": cover_stats,
        "route_stats": route_stats,
        "overview_html": overview_html,
        "filters": filters,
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
