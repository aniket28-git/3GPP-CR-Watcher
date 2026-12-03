"""Phase 11: the weekly overview - "what happened this week, per generation and per layer,
and how far are the teams with their decisions".

    overview(store, cfg, run_id)  -> dict used by the web page, the digest and the owner email:
        headline   total changes, High count for our stack, pre-filtered count, plenary
        matrix     generation x layer counts (and High counts) of this run's changed CRs
        narrative  3-5 AI bullets per generation (stored in cr_narrative, see below)
        bundles    feature bundles of this run, with their owners
        teams      decision progress per team (to decide, decided, overdue)
    build_narratives(...)         asks the LLM, validates, caches per run + prompt version

The narrative is built ONLY from this run's per-CR AI summaries and tags (Phase 8), never
from raw documents. Every bullet must cite CR numbers from its input; a bullet that cites
an unknown CR (or none) is dropped, so a bullet always links to real CRs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.tags import TagRules, bundles

log = logging.getLogger(__name__)

PROMPT_VERSION = "p11.1"
ROWS = [("NR", "5G NR"), ("LTE", "4G LTE"), ("multi-RAT", "Multi-RAT (EN-DC, inter-RAT)"),
        ("3G", "3G UMTS"), ("2G", "2G GSM"), ("6G", "6G")]
COLS = ["PHY", "MAC", "RLC", "PDCP", "RRC", "NAS", "Stage 2"]
SIX_G_TEXT = "No CRs yet – 6G is at study stage; tagging starts when spec numbers are allocated"
# "38.331 CR 5618" / "38.331 CR5618" / "TS 38.331 CR 5618" in a bullet's text or crs list
CR_REF = re.compile(r"(\d{2}\.\d{3})\s*CR\s*#?\s*(\d+)", re.I)


# ---- what changed in a run --------------------------------------------------------------------

def run_keys(store, run_id: int) -> list[tuple[str, str, str]]:
    """Distinct CR revisions with any event in the run, in event order."""
    return list(dict.fromkeys((r["spec"], r["cr_no"], r["rev"]) for r in store.events_for_run(run_id)))


def levels_for(store, keys) -> dict:
    """{key: impact level after lead corrections} ("" = no AI result)."""
    from cr_watcher.queue import impact_level
    from cr_watcher.summarize import effective
    ai, over = store.ai_by_key(keys), store.overrides_by_key(keys)
    return {k: impact_level(effective(ai.get(k), over.get(k, []))) for k in keys}


def matrix(store, run_id: int) -> dict:
    """Generation x layer counts for the run. A CR tagged NR + multi-RAT counts in both rows.

    returns {"rows": [{"gen", "label", "cells": {col: {"n", "high"}}, "total", "high"}], "cols": COLS}
    """
    keys = run_keys(store, run_id)
    tags = store.tags_by_key(keys)
    lv = levels_for(store, keys)
    rows = []
    for gen, label in ROWS:
        mine = [k for k in keys if gen in tags.get(k, {}).get("generation", [])]
        cells = {}
        for col in COLS:
            ks = [k for k in mine if col in tags[k]["layer"]]
            cells[col] = {"n": len(ks), "high": sum(lv[k] == "High" for k in ks)}
        rows.append({"gen": gen, "label": label, "cells": cells, "total": len(mine),
                     "high": sum(lv[k] == "High" for k in mine)})
    return {"rows": rows, "cols": COLS, "six_g_text": SIX_G_TEXT}


def plenary(store, run_id: int) -> str:
    """The plenary/plenaries this run follows: most frequent TSG meeting per TSG among
    this run's CRs that have a TSG meeting (e.g. "RAN#114, CT#114")."""
    meetings = Counter(r["tsg_meeting"] for r in store.events_for_run(run_id) if r["tsg_meeting"])
    best: dict[str, tuple[int, str]] = {}
    for m, n in meetings.items():
        tsg = m.split("#")[0]
        if tsg not in best or n > best[tsg][0]:
            best[tsg] = (n, m)
    return ", ".join(m for _, m in sorted(best.values(), reverse=True))


# ---- narrative per generation ---------------------------------------------------------------

def narrative_inputs(store, run_id: int) -> dict[str, list[dict]]:
    """{generation: [one dict per CR with an AI result]} for this run; empty generations omitted."""
    from cr_watcher.summarize import effective
    keys = run_keys(store, run_id)
    tags, crs = store.tags_by_key(keys), store.crs_by_key(keys)
    ai, over = store.ai_by_key(keys), store.overrides_by_key(keys)
    lv = levels_for(store, keys)
    out: dict[str, list[dict]] = {}
    for k in keys:
        view = effective(ai.get(k), over.get(k, []))
        if k not in crs or not view or view.get("status") != "ok":
            continue                                    # only CRs with an AI summary
        t = tags.get(k, {"generation": [], "layer": [], "feature": []})
        item = {"ref": f"{k[0]} CR {k[1]}", "key": k, "title": crs[k]["title"], "summary": view["summary"],
                "level": lv[k], "layers": ", ".join(f"{layer} {v['rating']}" for layer, v in view["impact"].items()
                                                    if v["rating"] in ("High", "Medium", "Low")) or "no UE layer impact",
                "features": t["feature"], "wi": crs[k]["wi"]}
        for g in t["generation"]:
            out.setdefault(g, []).append(item)
    return out


def build_prompt(gen: str, items: list[dict], cfg) -> tuple[str, str]:
    system = ("You write the weekly 3GPP CR overview for a UE modem protocol-stack team. "
              "From the list of this week's CRs (each with an AI summary and impact), write 3 to 5 short bullets "
              f"for {gen}: group related CRs (same feature or work item), say what changes for the UE and how "
              "important it is. Use ONLY the information given. Every bullet must cite the CR numbers it is about, "
              "exactly as given (e.g. \"38.331 CR 5618\").\n"
              f"Team profile: {cfg.team_profile or 'UE modem protocol stack'}\n\n"
              'Reply with ONE JSON object only: {"bullets": [{"text": "...", "crs": ["38.331 CR 5618", ...]}]}')
    lines = [f"- {i['ref']} | {i['title']} | impact {i['level'] or 'not rated'} ({i['layers']}) | "
             f"features {', '.join(i['features']) or '-'} | WI {i['wi'] or '-'}\n  {i['summary']}" for i in items]
    return system, f"Generation: {gen}\nThis week's CRs ({len(items)}):\n" + "\n".join(lines)


def norm_ref(text: str) -> Optional[str]:
    m = CR_REF.search(text or "")
    return f"{m.group(1)} CR {int(m.group(2)):04d}" if m else None


def validate(answer: str, allowed: set[str]) -> tuple[list[dict], list[str]]:
    """Parse the bullets; keep those whose cited CRs are all in `allowed` (normalised refs).

    returns (kept bullets [{"text", "crs"}], reasons for dropped ones). Raises ValueError for no JSON.
    """
    m = re.search(r"\{.*\}", answer or "", re.S)
    if not m:
        raise ValueError("no JSON object in the answer")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON: {exc.msg}") from exc
    kept, dropped = [], []
    for b in data.get("bullets") or []:
        text = str((b or {}).get("text") or "").strip()
        cited = {norm_ref(c) for c in (b.get("crs") or []) if norm_ref(str(c))}
        cited |= {f"{s} CR {int(n):04d}" for s, n in CR_REF.findall(text)}   # refs written in the text count too
        if not text:
            continue
        if not cited:
            dropped.append(f"cites no CR: {text[:80]}")
        elif cited - allowed:
            dropped.append(f"cites CRs not in this run ({', '.join(sorted(cited - allowed))}): {text[:80]}")
        else:
            kept.append({"text": text[:600], "crs": sorted(cited)})
    return kept[:5], dropped


@dataclass
class NarrativeStats:
    built: int = 0
    cached: int = 0
    failed: list[str] = field(default_factory=list)
    dropped: int = 0
    off_reason: str = ""

    @property
    def summary_line(self) -> str:
        if self.off_reason:
            return f"Narrative: off - {self.off_reason}"
        return (f"Narrative: {self.built} generations written, {self.cached} unchanged, "
                f"{self.dropped} bullets dropped (unknown CRs), {len(self.failed)} failed")


def build_narratives(store, cfg, run_id: int, client, force: bool = False) -> NarrativeStats:
    """One narrative per generation with AI-summarised CRs in this run. Never raises."""
    stats = NarrativeStats()
    if client is None:
        stats.off_reason = "no LLM client"
        return stats
    for gen, items in narrative_inputs(store, run_id).items():
        system, user = build_prompt(gen, items, cfg)
        h = hashlib.sha256(f"{PROMPT_VERSION}\n{system}\n{user}".encode("utf-8")).hexdigest()[:16]
        old = store.db.execute("SELECT * FROM cr_narrative WHERE run_id=? AND generation=?", (run_id, gen)).fetchone()
        if not force and old and old["status"] == "ok" and old["input_hash"] == h:
            stats.cached += 1
            continue
        allowed = {norm_ref(i["ref"]) for i in items} - {None}
        account_problem = False
        try:
            kept, dropped = validate(client.complete(system, [{"role": "user", "content": user}]), allowed)
            stats.dropped += len(dropped)
            for d in dropped:
                log.info("%s narrative: dropped bullet - %s", gen, d)
            status, err = ("ok", "; ".join(dropped)[:1000] or None) if kept else ("failed", "no valid bullet")
        except Exception as exc:  # noqa: BLE001 - the overview must never fail the run
            kept, status, err = [], "failed", f"{type(exc).__name__}: {exc}"[:500]
            account_problem = getattr(exc, "account_level", False)
        store.db.execute("INSERT OR REPLACE INTO cr_narrative (run_id, generation, bullets, model, prompt_version, "
                         "input_hash, status, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (run_id, gen, json.dumps(kept), getattr(client, "model", ""), PROMPT_VERSION, h, status, err,
                          datetime.now(timezone.utc).isoformat(timespec="seconds")))
        store.db.commit()
        if status == "ok":
            stats.built += 1
        else:
            stats.failed.append(f"{gen}: {err}")
            if account_problem:
                break                                   # e.g. no API credit: do not try every generation
    return stats


# ---- the whole overview ------------------------------------------------------------------------

def overview(store, cfg, run_id: Optional[int]) -> Optional[dict]:
    """Everything the overview page / digest section / owner email shows for one run."""
    from cr_watcher.queue import collect, team_overview
    from cr_watcher.routing import RoutingError, effective_route, load_owners
    if run_id is None:
        return None
    keys = run_keys(store, run_id)
    events = store.events_for_run(run_id)
    lv = levels_for(store, keys)
    routes = store.routes_by_key(keys)
    try:
        owners = load_owners(cfg.owners_file)
    except RoutingError:
        owners = None
    rv = {k: effective_route(routes[k], store.cr_overrides(k[0], k[1]), owners) for k in keys if k in routes}

    # narratives (stored) - keep the ROWS order, omit generations without one
    stored = {r["generation"]: r for r in store.db.execute("SELECT * FROM cr_narrative WHERE run_id=?", (run_id,))}
    crs = store.crs_by_key(keys)
    narr = []
    for gen, label in ROWS:
        r = stored.get(gen)
        if r and r["status"] == "ok":
            bullets = json.loads(r["bullets"])
            for b in bullets:   # attach links: "38.331 CR 5618" -> (spec, cr_no) of this run
                b["links"] = [(ref, k[0], k[1]) for ref in b["crs"] for k in keys
                              if f"{k[0]} CR {int(k[1]):04d}" == ref and k[1].isdigit()][:12]
            narr.append({"gen": gen, "label": label, "bullets": bullets, "model": r["model"]})

    # bundles of this run with owners
    recs = [CrRecord(**{f: (crs[k][f] or "") for f in RECORD_FIELDS}) for k in keys if k in crs]
    bl = []
    for b in bundles(recs, TagRules(cfg.tag_rules)):
        ks = [r.key for r in b["records"]]
        own = sorted({rv[k]["owner_lead"] if rv.get(k) and rv[k].get("owner_lead") else rv[k]["owner"]
                      for k in ks if rv.get(k)})
        bl.append({"wi": b["wi"], "meeting": b["meeting"], "n": len(ks),
                   "specs": ", ".join(f"{s} ×{n}" for s, n in sorted(b["specs"].items())),
                   "high": sum(lv.get(k) == "High" for k in ks), "owners": own})

    # decision progress per team (+ overdue: undecided and first emailed >= reminder_days ago)
    items = collect(store, owners)
    teams = team_overview(items, owners)
    days = int(cfg.mail_opt("reminder_days"))
    first_mail: dict = {}
    for r in store.db.execute("SELECT keys, created_at FROM cr_mail WHERE kind IN ('weekly', 'high') ORDER BY id"):
        for k in json.loads(r["keys"] or "[]"):
            first_mail.setdefault(tuple(k), r["created_at"])
    now = datetime.now(timezone.utc)
    for t in teams:
        mine = [i for i in items if i.owner == t["module"] and i.to_decide]
        t["overdue"] = sum(1 for i in mine if i.key in first_mail
                           and now - datetime.fromisoformat(first_mail[i.key]) >= timedelta(days=days))
        t["decided"] = sum(1 for i in items if i.owner == t["module"] and i.state["status"] == "decided")

    run = store.get_run(run_id)
    return {
        "run_id": run_id,
        "run_date": datetime.fromisoformat(run["started_at"]).astimezone().strftime("%d %b %Y") if run else "",
        "headline": {"changes": len(events), "crs": len(keys), "high": sum(v == "High" for v in lv.values()),
                     "prefiltered": sum(1 for v in rv.values() if v["prefiltered"]),
                     "rated": sum(1 for v in lv.values() if v), "plenary": plenary(store, run_id),
                     "specs": len({k[0] for k in keys})},
        "matrix": matrix(store, run_id),
        "narrative": narr,
        "bundles": bl,
        "teams": teams,
    }


def render_section(ov: dict, base: str, show_bundles: bool = True) -> str:
    """The overview as an HTML fragment (inline styles) for the page, the digest and emails."""
    from pathlib import Path as _P
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    env = Environment(loader=FileSystemLoader(_P(__file__).parent / "templates"),
                      autoescape=select_autoescape(["html", "j2"]))
    if not show_bundles:
        ov = {**ov, "bundles": []}      # the digest lists bundles itself, with in-page links
    return env.get_template("overview_section.html.j2").render(ov=ov, base=base.rstrip("/"))
