"""Flask application: four screens plus a small JSON API for the Run button.

    /                dashboard: last run, per-spec counts, Run now / Create baseline
    /digests         every run; open its digest
    /digest/<id>     the digest HTML of one run (same renderer as the weekly file)
    /crs             search all stored CRs
    /cr/<spec>/<no>  all revisions + change history of one CR
    /settings        edit config.yaml from a form
    POST /api/run    start a job;  GET /api/job  poll its progress

Flask idiom: `@app.get("/path")` registers the function below it as the
handler for that URL (a decorator = a function that wraps another function).
"""

from __future__ import annotations

import re
import secrets
import threading
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Optional

import yaml
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request, session,
                   url_for)

from cr_watcher import __version__
from cr_watcher.config import DEFAULT_CONFIG, Config, load_config
from cr_watcher.fetch import build_url
from cr_watcher.report import CR_DETAILS, TDOC_DOWNLOAD, TDOC_VIEW, _status_class, build_context, render
from cr_watcher.store import Store
from cr_watcher.enrich import CoverError, TDocDownloader, pick_word_file
from markupsafe import Markup
from cr_watcher.routing import (RoutingError, effective_route, fallback_route, load_owners, load_product,
                                prefilter, route)
from cr_watcher.summarize import OVERRIDABLE, OVERRIDE_CHOICES, UE_LAYERS, effective
from cr_watcher.tags import GENERATIONS, LAYERS, TagRules
from cr_watcher.web import queries as q
from cr_watcher.web.jobs import Busy, JobManager
from cr_watcher.web.maintenance import TASKS, read_params
from cr_watcher import decisions as dec
from cr_watcher.queue import collect, impact_level, team_overview

SPEC_RE = re.compile(r"^\d{2}\.\d{3}(-\d+)?$")
VALID_CATS = ["A", "B", "C", "D", "E", "F"]

# Phase 12.11: one small "download" picture used next to everything that can be downloaded.
# Markup(...) tells Jinja the text is safe HTML, so it is not escaped when inserted.
DL_ICON = Markup('<svg class="dl" viewBox="0 0 24 24" aria-hidden="true">'
                 '<path d="M12 4v11M7 10.5l5 5 5-5M5 20h14"/></svg>')


def create_app(cfg: Config, config_path: Optional[Path] = None,
               offline_sources: Optional[list[tuple[str, Path]]] = None,
               allow_live: bool = True, host: str = "127.0.0.1", port: int = 8765) -> Flask:
    app = Flask(__name__)
    app.secret_key = secrets.token_hex(16)        # signs the flash-message cookie
    csrf_token = secrets.token_urlsafe(24)        # must accompany every POST

    # Mutable state shared by the handlers (closure variables, like statics in a C file)
    state = {
        "cfg": cfg,
        "config_path": (config_path or DEFAULT_CONFIG).resolve(),
        "jobs": JobManager(),
        "tdoc_lock": threading.Lock(),
    }
    sources: list[tuple[str, Optional[Path]]] = []
    if allow_live:
        sources.append(("3GPP portal (live)", None))
    sources += list(offline_sources or [])
    demo_mode = not allow_live
    app.extensions["crw"] = state  # lets tests reach the job manager

    # ---- helpers available in every template --------------------------------
    @app.template_filter("when")
    def when(iso: Optional[str]) -> str:
        if not iso:
            return "–"
        return datetime.fromisoformat(iso).astimezone().strftime("%d %b %Y, %H:%M")

    @app.context_processor
    def inject() -> dict:
        return {"csrf_token": csrf_token, "version": __version__, "demo_mode": demo_mode,
                "cfg": state["cfg"], "status_class": _status_class,
                "tdoc_view": TDOC_VIEW, "tdoc_dl": TDOC_DOWNLOAD, "cr_details": CR_DETAILS,
                "dl_icon": DL_ICON}

    # ---- safety for a local web server ------------------------------------------
    @app.before_request
    def guard():
        # Refuse requests whose Host header is not this server (blocks "DNS rebinding"
        # tricks where a web page in your browser tries to talk to localhost).
        if host in ("127.0.0.1", "localhost"):
            if request.host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                abort(403)
        if request.method == "POST":
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not sent or not secrets.compare_digest(sent, csrf_token):
                abort(403)

    def db():
        return q.connect(state["cfg"].db_path)

    def routing_files():
        """(owners, product, error) - re-read on every request so edits show at once."""
        try:
            return load_owners(state["cfg"].owners_file), load_product(state["cfg"].product_file), ""
        except RoutingError as exc:
            return None, None, str(exc)

    # ---- dashboard -------------------------------------------------------------------
    @app.get("/")
    def dashboard():
        cfg = state["cfg"]
        con = db()
        try:
            runs = q.runs_with_counts(con, limit=50)
            last_run = next((r for r in runs if r["kind"] == "run" and r["finished_at"]), None)
            last_any = next((r for r in runs if r["finished_at"]), None)
            total = con.execute("SELECT COUNT(*) FROM cr").fetchone()[0]
            overview = q.spec_overview(con, cfg.specs, last_run["run_id"] if last_run else None)
            recent = q.recent_events(con, last_run["run_id"]) if last_run else []
        finally:
            con.close()
        owners = routing_files()[0]
        with Store(cfg.db_path) as st:            # Phase 10: open items per team
            teams = team_overview(collect(st, owners), owners) if owners else []
        return render_template("dashboard.html", runs=runs, last_run=last_run, last_any=last_any,
                               total=total, overview=overview, recent=recent, sources=sources,
                               job=state["jobs"].current, live=allow_live, teams=teams)

    # ---- run API -------------------------------------------------------------------------
    @app.post("/api/run")
    def api_run():
        # kind: 'run' / 'backfill' (dashboard) or a maintenance step from the Settings page (Phase 12.1)
        kind = request.form.get("kind", "run")
        if kind not in ("run", "backfill") and kind not in TASKS:
            abort(400)
        try:
            label, path = sources[int(request.form.get("source", 0))]
        except (ValueError, IndexError):
            abort(400)
        params = read_params(TASKS[kind], request.form) if kind in TASKS else {}
        try:
            job = state["jobs"].start(kind, state["cfg"], label, path, params)
        except Busy:
            return jsonify({"error": "A run is already in progress."}), 409
        return jsonify(job.to_json()), 202

    @app.get("/api/job")
    def api_job():
        job = state["jobs"].current
        return jsonify(job.to_json() if job else None)

    # ---- digests ---------------------------------------------------------------------------
    @app.get("/digests")
    def digests():
        con = db()
        try:
            runs = q.runs_with_counts(con)
        finally:
            con.close()
        return render_template("digests.html", runs=runs)

    @app.get("/digest/<int:run_id>")
    def digest(run_id: int):
        with Store(state["cfg"].db_path) as st:
            run = st.get_run(run_id)
            if run is None or run["kind"] != "run":
                abort(404)
            html = render(build_context(st, state["cfg"], run_id))
        if not request.args.get("download"):
            # Phase 12.11: opened in the UI, the digest's zip links go through this server
            # (the saved/emailed file keeps the portal links so it works on its own)
            prefix = TDOC_DOWNLOAD.split("{}")[0]
            html = re.sub(re.escape(prefix) + r"([A-Za-z0-9_-]+)", lambda m: url_for("tdoc_file", tdoc=m.group(1), kind="zip"), html)
        resp = Response(html, mimetype="text/html")
        if request.args.get("download"):
            day = run["started_at"][:10]
            resp.headers["Content-Disposition"] = f'attachment; filename="cr-digest-{day}-run{run_id}.html"'
        return resp

    # ---- Phase 12.11: TDoc downloads through this server ------------------------------------
    # The portal's own download link sends the browser to the 3GPP file server, which refuses
    # some file names (a '+' in the name gives 403). The tool already knows how to get those
    # files (enrich.TDocDownloader: cache first, then the portal with the fixed-up spellings),
    # so the UI downloads through it and keeps the zip in data/cache/tdocs for next time.
    def tdoc_downloader() -> TDocDownloader:
        if "tdoc_dl" not in state:
            if allow_live:
                state["tdoc_dl"] = TDocDownloader(state["cfg"])
            else:   # demo: the saved zips next to the offline sources
                dirs = []
                for _, d in sources:
                    if d is not None:
                        dirs += [d, d / "coversheets", d.parent / "coversheets"]
                state["tdoc_dl"] = TDocDownloader(state["cfg"], offline_dirs=dirs)
        return state["tdoc_dl"]

    @app.get("/tdoc/<tdoc>/<kind>")
    def tdoc_file(tdoc: str, kind: str):
        if kind not in ("zip", "word") or not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", tdoc):
            abort(404)
        try:
            with state["tdoc_lock"]:            # one download at a time, like the runs
                body = tdoc_downloader().get_zip(tdoc)
            if kind == "zip":
                name, data, mime = f"{tdoc}.zip", body, "application/zip"
            else:
                inner, data = pick_word_file(body, tdoc)
                name = Path(inner).name
                mime = ("application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                        if name.lower().endswith(".docx") else "application/msword")
        except CoverError as exc:
            return render_template("message.html", title=f"{tdoc} could not be downloaded",
                                   text=f"{exc}. You can still open it on the 3GPP portal.",
                                   link=TDOC_VIEW.format(tdoc), link_text=f"Open {tdoc} on the portal"), 502
        resp = Response(data, mimetype=mime)
        safe = re.sub(r'[^A-Za-z0-9._+ -]', "_", name)
        resp.headers["Content-Disposition"] = f'attachment; filename="{safe}"'
        return resp

    # ---- CR search ---------------------------------------------------------------------------
    @app.get("/crs")
    def crs():
        filters = {k: request.args.get(k, "").strip() for k in
                   ("spec", "release", "category", "wg_status", "tsg_status", "q", "gen", "layer", "feature",
                    "owner", "prefiltered", "run", "ctext", "cpart")}
        page = max(request.args.get("page", 1, type=int), 1)
        from cr_watcher.changes import PARTS, search_changes   # Phase 12.8: words inside the changes
        if filters["cpart"] not in PARTS:
            filters["cpart"] = ""
        con = db()
        try:
            matches = search_changes(con, filters["ctext"], filters["cpart"] or "changed") if filters["ctext"] else None
            rows, total = q.search_crs(con, {**filters, "change_keys": list(matches) if matches is not None else None}, page)
            options = {c: q.distinct(con, c) for c in ("spec", "release", "category", "wg_status", "tsg_status")}
            present_gen, present_layer = set(q.tag_values(con, "generation")), set(q.tag_values(con, "layer"))
            options["gen"] = [g for g in GENERATIONS if g in present_gen]
            options["layer"] = [x for x in LAYERS if x in present_layer]
            options["feature"] = q.tag_values(con, "feature")
            options["owner"] = q.route_owners(con)
            options["prefiltered"] = ["yes", "no"]
            tags = q.tags_for(con, [(r["spec"], r["cr_no"], r["rev"]) for r in rows])
            owners = routing_files()[0]
            for r in rows:
                r["tags"] = tags.get((r["spec"], r["cr_no"], r["rev"]), {"generation": [], "layer": [], "feature": []})
                r["route"] = q.route_for(con, r["spec"], r["cr_no"], owners).get(r["rev"])
                r["match"] = (matches or {}).get((r["spec"], r["cr_no"], r["rev"]))
        finally:
            con.close()
        pages = max((total + q.PAGE_SIZE - 1) // q.PAGE_SIZE, 1)
        args = {k: v for k, v in filters.items() if v}
        return render_template("crs.html", rows=rows, total=total, page=page, pages=pages,
                               filters=filters, options=options, args=args, parts=PARTS)

    @app.get("/cr/<spec>/<cr_no>")
    def cr_detail(spec: str, cr_no: str):
        con = db()
        try:
            revs, events = q.cr_history(con, spec, cr_no)
            covers = q.covers_for(con, spec, cr_no)      # Phase 7: {rev: cover sheet}
            ai = q.ai_for(con, spec, cr_no)              # Phase 8: {rev: AI view with overrides}
            owners, _, routing_error = routing_files()
            routes = q.route_for(con, spec, cr_no, owners)  # Phase 9: {rev: route view}
            decided = con.execute("SELECT * FROM cr_decision WHERE spec=? AND cr_no=? ORDER BY id",
                                  (spec, cr_no)).fetchall()
            mails = [dict(m) for m in con.execute("SELECT * FROM cr_mail WHERE keys LIKE ? ORDER BY id",
                                                  (f'%["{spec}", "{cr_no}", %',))]
            overrides = con.execute("SELECT * FROM cr_override WHERE spec=? AND cr_no=? ORDER BY id",
                                    (spec, cr_no)).fetchall()
            from cr_watcher.changes import changes_view          # Phase 12.4: {rev: tracked text changes}
            changes = {r["rev"]: changes_view(r) for r in con.execute(
                "SELECT * FROM cr_changes WHERE spec=? AND cr_no=?", (spec, cr_no))}
            from cr_watcher.discussions import discussion_view    # Phase 12: newest revision's discussion
            disc_rows = {r["rev"]: r for r in con.execute("SELECT * FROM cr_discussion WHERE spec=? AND cr_no=?",
                                                          (spec, cr_no))}
            related, tags = [], {"generation": [], "layer": [], "feature": []}
            if revs:
                rules = TagRules(state["cfg"].tag_rules)
                related = q.related_crs(con, revs[-1], rules.no_bundle)
                tags = q.tags_for(con, [(spec, cr_no, revs[-1]["rev"])]).get((spec, cr_no, revs[-1]["rev"]), tags)
        finally:
            con.close()
        if not revs:
            abort(404)
        return render_template("cr_detail.html", spec=spec, cr_no=cr_no, revs=revs, events=events,
                               related=related, tags=tags, covers=covers, changes=changes,
                               readable_revs=[rev for rev, c in covers.items() if c["readable"]],
                               ai=ai, layers=UE_LAYERS, choices=OVERRIDE_CHOICES, rubric=state["cfg"].impact_rubric,
                               who=session.get("who", ""), routes=routes, owners=owners,
                               routing_error=routing_error,
                               dstate=dec.state(revs[-1]["rev"], decided), decided=decided,
                               decisions=dec.DECISIONS, detail_labels=dec.DETAIL_LABEL,
                               level=impact_level(ai.get(revs[-1]["rev"])),
                               disc=discussion_view(next((disc_rows[r["rev"]] for r in reversed(revs) if r["rev"] in disc_rows), None)),
                               timeline=timeline(revs, events, routes, overrides, mails, decided, owners),
                               portal_url=build_url(spec, state["cfg"].release_ids, 0))

    # ---- Phase 8: a lead corrects an AI value ----------------------------------------------------
    @app.post("/cr/<spec>/<cr_no>/<rev>/override")
    def override(spec: str, cr_no: str, rev: str):
        f = request.form
        field, new = f.get("field", ""), f.get("new", "")
        who, comment = f.get("who", "").strip()[:60], f.get("comment", "").strip()[:500]
        back = redirect(url_for("cr_detail", spec=spec, cr_no=cr_no) + "#ai")
        if field not in OVERRIDABLE or new not in OVERRIDE_CHOICES[field]:
            flash("Choose a field and one of its values.", "warn")
            return back
        if not who:
            flash("Enter your name, so others know who corrected it.", "warn")
            return back
        con = db()
        try:
            if con.execute("SELECT 1 FROM cr WHERE spec=? AND cr_no=? AND rev=?", (spec, cr_no, rev)).fetchone() is None:
                abort(404)
            view = q.ai_for(con, spec, cr_no).get(rev)
        finally:
            con.close()
        old = ""
        if view:
            old = (view["impact"][field.split(".", 1)[1]]["rating"] if field.startswith("impact.")
                   else view[field]["value"])
        with Store(state["cfg"].db_path) as st:
            st.add_override((spec, cr_no, rev), field, old, new, who, comment)
        session["who"] = who            # pre-fills the name next time (signed cookie)
        flash(f"Saved: {field} {old or '–'} → {new} by {who}.", "ok")
        return back

    def timeline(revs, events, routes, overrides, mails, decided, owners) -> list[tuple[str, str]]:
        """(ISO time, text) for everything that happened to this CR, oldest first."""
        lead = (lambda m: owners.lead(m)) if owners else (lambda m: m)
        t = [(r["first_seen"], f"rev {r['rev']} first seen") for r in revs if r["first_seen"]]
        words = {"new": "new CR", "revised": "new revision", "status_change": "status change"}
        t += [(e["started_at"], f"run #{e['run_id']}: {words[e['event']]} (rev {e['rev']})"
               + (f" – {e['field'].upper()} {e['old_status'] or '–'} → {e['new_status'] or '–'}" if e["event"] == "status_change" else ""))
              for e in events]
        t += [(r["updated_at"], f"routed to {lead(r['auto_owner'])} ({r['rule_id'] if r['source'] != 'lead' else 'rules'}), rev {rev}")
              for rev, r in routes.items()]
        for o in overrides:
            if o["field"] == "owner":
                t.append((o["at"], f"reassigned to {lead(o['new'])} by {o['who']}"))
            elif o["field"] == "prefilter":
                t.append((o["at"], f"{'restored' if o['new'] == 'restored' else 'pre-filtered again'} by {o['who']}"))
            else:
                t.append((o["at"], f"AI value corrected by {o['who']}: {o['field']} {o['old'] or '–'} → {o['new']}"))
        kinds = {"weekly": "weekly email", "high": "High-impact email", "reminder": "reminder", "owner": "owner overview"}
        t += [(m["created_at"], f"{kinds.get(m['kind'], m['kind'])} to {m['to_addr']}"
               + (" (preview, not sent)" if m["mode"] != "smtp" else "")) for m in mails if m["kind"] != "owner"]
        t += [(d["decided_at"], f"decided “{d['decision']}”{' (' + d['detail'] + ')' if d['detail'] else ''} by "
               f"{d['decided_by']} via {d['channel']} (rev {d['rev']})") for d in decided]
        return sorted(t, key=lambda x: x[0] or "")

    # ---- Phase 9: reassign / confirm / restore ----------------------------------------------------
    @app.post("/cr/<spec>/<cr_no>/<rev>/route")
    def route_action(spec: str, cr_no: str, rev: str):
        f = request.form
        action = f.get("action", "")
        who, comment = f.get("who", "").strip()[:60], f.get("comment", "").strip()[:500]
        back = redirect(url_for("cr_detail", spec=spec, cr_no=cr_no) + "#routing")
        if not who:
            flash("Enter your name, so others know who changed the routing.", "warn")
            return back
        owners, _, err = routing_files()
        con = db()
        try:
            view = q.route_for(con, spec, cr_no, owners).get(rev)
        finally:
            con.close()
        if view is None:
            abort(404)
        key = (spec, cr_no, rev)
        with Store(state["cfg"].db_path) as st:
            if action in ("reassign", "confirm"):
                new = view["owner"] if action == "confirm" else f.get("owner", "")
                if owners is None or new not in owners.modules:
                    flash(err or "Choose one of the modules from owners.yaml.", "warn")
                    return back
                st.add_override(key, "owner", view["owner"], new, who, comment)
                flash(f"Owner: {owners.lead(view['owner'])} → {owners.lead(new)} ({who}). Kept on later runs and revisions.", "ok")
            elif action in ("restore", "prefilter"):
                st.add_override(key, "prefilter", "prefiltered" if action == "restore" else "restored",
                                "restored" if action == "restore" else "prefiltered", who, comment)
                flash("Restored: no longer pre-filtered." if action == "restore" else "Pre-filtered again.", "ok")
            else:
                abort(400)
        session["who"] = who
        return back

    # ---- settings ------------------------------------------------------------------------------
    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        cfg_path: Path = state["config_path"]
        errors: list[str] = []
        form = None
        if request.method == "POST":
            form = request.form
            specs = [s.strip() for s in re.split(r"[,\s]+", form.get("specs", "")) if s.strip()]
            bad = [s for s in specs if not SPEC_RE.match(s)]
            if not specs:
                errors.append("Add at least one spec.")
            if bad:
                errors.append(f"Not a spec number: {', '.join(bad)} (expected e.g. 38.331).")
            try:
                min_rel, max_rel = int(form.get("min_release", "")), int(form.get("max_release", ""))
                if not 8 <= min_rel <= max_rel <= 30:
                    errors.append("Releases must satisfy 8 ≤ from ≤ to ≤ 30.")
            except ValueError:
                errors.append("Releases must be whole numbers.")
                min_rel = max_rel = 0
            cats = [c for c in form.getlist("categories_first") if c in VALID_CATS]
            proxy = form.get("proxy", "").strip() or None
            if proxy and not re.match(r"^https?://\S+$", proxy):
                errors.append("Proxy must look like http://proxy.company:8080")
            try:
                delay = float(form.get("request_delay_s", "2"))
                ttl = float(form.get("cache_ttl_hours", "12"))
                if delay < 0 or ttl < 0:
                    raise ValueError
            except ValueError:
                errors.append("Delay and cache time must be numbers ≥ 0.")
                delay, ttl = 2.0, 12.0
            output_dir = form.get("output_dir", "").strip() or "reports/"

            if not errors:
                old = state["cfg"]
                with open(cfg_path, encoding="utf-8") as fh:
                    raw = yaml.safe_load(fh) or {}
                raw.update({"specs": specs, "min_release": min_rel, "max_release": max_rel,
                            "categories_first": cats, "proxy": proxy, "output_dir": output_dir,
                            "request_delay_s": delay, "cache_ttl_hours": ttl})
                header = ("# 3GPP CR watcher - configuration. Last saved from the web UI on "
                          f"{datetime.now():%d %b %Y %H:%M}.\n# Paths are relative to this file.\n")
                # Phase 12.10: the dump drops comments, so keep the previous file next to it first
                cfg_path.with_name(cfg_path.name + ".bak").write_text(cfg_path.read_text(encoding="utf-8"),
                                                                     encoding="utf-8")
                cfg_path.write_text(header + yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
                                    encoding="utf-8")
                state["cfg"] = load_config(cfg_path)
                flash("Settings saved.", "ok")
                if (min_rel, max_rel) != (old.min_release, old.max_release):
                    flash("Release range changed: click “Rebuild baseline” on the dashboard before the next "
                          "weekly run, otherwise the newly included CRs show up as new.", "warn")
                return redirect(url_for("settings"))
        with open(cfg_path, encoding="utf-8") as fh:
            raw_now = yaml.safe_load(fh) or {}
        return render_template("settings.html", errors=errors, form=form, cfg_path=cfg_path,
                               all_cats=VALID_CATS, raw_output_dir=raw_now.get("output_dir", "reports/"),
                               tasks=list(TASKS.values()), job=state["jobs"].current, sources=sources,
                               **routing_panel(), **status_panel())

    def status_panel() -> dict:
        """Phase 12.10: the four status tiles at the top of Settings (AI, email, routing, data)."""
        from cr_watcher.summarize import make_client
        cfg = state["cfg"]
        _, ai_off = make_client(cfg)
        owners, _, err = routing_files()
        con = db()
        try:
            crs = con.execute("SELECT COUNT(*) FROM (SELECT DISTINCT spec, cr_no FROM cr)").fetchone()[0]
            last = con.execute("SELECT started_at FROM run WHERE kind='run' AND finished_at IS NOT NULL "
                               "ORDER BY run_id DESC LIMIT 1").fetchone()
            covers = con.execute("SELECT COUNT(*) FROM cr_cover WHERE status IN ('ok','partial')").fetchone()[0]
        finally:
            con.close()
        llm = cfg.llm
        return {"status": {
            "ai": {"on": not ai_off, "reason": ai_off, "provider": (llm.get("provider") or "anthropic"),
                   "model": llm.get("model") or "claude-sonnet-5-5", "key_env": llm.get("api_key_env") or "ANTHROPIC_API_KEY"},
            "mail": {"mode": cfg.mail_opt("mode"), "decision_mode": cfg.mail_opt("decision_mode"),
                     "host": cfg.mail_opt("host"), "owner": cfg.mail_opt("owner_email"),
                     "reminder_days": cfg.mail_opt("reminder_days")},
            "routing": {"ok": not err, "error": err, "modules": len(owners.modules) if owners else 0,
                        "rules": len(owners.rules) if owners else 0},
            "data": {"crs": crs, "covers": covers, "last_run": last[0] if last else None},
        }}

    def routing_panel() -> dict:
        """Phase 9 part of the Settings page: both files read-only plus the 'Test a CR' box."""
        cfg = state["cfg"]
        owners, product, err = routing_files()
        texts = {}
        for name, path in (("owners", cfg.owners_file), ("product", cfg.product_file)):
            texts[name] = (str(path), path.read_text(encoding="utf-8") if path.exists() else "(file not found)")
        t = {k: request.args.get(f"t_{k}", "").strip() for k in ("spec", "cr", "rev", "clauses", "features", "wi")}
        test = None
        if (t["spec"] or t["cr"]) and owners:
            test = test_route(owners, product, t)
        return {"routing_files": texts, "routing_error": err, "t": t, "test": test}

    def test_route(owners, product, t: dict) -> dict:
        """Run the rules on a stored CR (spec + CR number) and/or typed-in values."""
        from cr_watcher.report import cover_view
        cr = {"spec": t["spec"], "cr_no": t["cr"] or "?", "rev": t["rev"] or "-", "category": "", "title": "", "wi": t["wi"]}
        tags = {"generation": [], "layer": [], "feature": []}
        cover, ai_view, found = {}, None, False
        if t["spec"] and t["cr"]:
            con = db()
            try:
                row = con.execute("SELECT * FROM cr WHERE spec=? AND cr_no=? " + ("AND rev=? " if t["rev"] else "") +
                                  "ORDER BY CASE WHEN rev = '-' THEN -1 ELSE CAST(rev AS INTEGER) END DESC LIMIT 1", (t["spec"], t["cr"], *([t["rev"]] if t["rev"] else []))).fetchone()
                if row:
                    found, cr = True, dict(row)
                    key = (cr["spec"], cr["cr_no"], cr["rev"])
                    tags = q.tags_for(con, [key]).get(key, tags)
                    cv = con.execute("SELECT * FROM cr_cover WHERE spec=? AND cr_no=? AND rev=?", key).fetchone()
                    cover = cover_view(cv) or {}
                    ai_row = con.execute("SELECT * FROM cr_ai WHERE spec=? AND cr_no=? AND rev=?", key).fetchone()
                    ov = con.execute("SELECT * FROM cr_override WHERE spec=? AND cr_no=? AND rev=?", key).fetchall()
                    ai_view = effective(ai_row, ov)
            finally:
                con.close()
        # typed-in values replace the stored ones ("what if this CR touched clause 5.3.5.3?")
        if t["clauses"]:
            cover = {**cover, "clauses": t["clauses"]}
        if t["features"]:
            tags = {**tags, "feature": [x.strip() for x in t["features"].split(",") if x.strip()]}
        if t["wi"]:
            cr["wi"] = t["wi"]
        r = route(owners, cr, tags, cover)
        trace = r.trace if r else [f"{rule.rule_id}: no" for rule in owners.rules]
        r = r or fallback_route(owners)
        pre, why = prefilter(product, cr, tags, ai_view)
        return {"found": found, "cr": cr, "clauses": (cover or {}).get("clauses", ""), "features": tags.get("feature", []),
                "owner": r.owner, "owner_lead": owners.lead(r.owner), "notify": [owners.lead(n) for n in r.notify],
                "rule_id": r.rule_id, "source": r.source, "trace": trace, "prefiltered": pre, "reason": why}

    @app.errorhandler(404)
    def not_found(_):
        return render_template("message.html", title="Not found", text="That page or CR does not exist."), 404

    @app.errorhandler(403)
    def forbidden(_):
        return render_template("message.html", title="Not allowed",
                               text="The request was refused (missing or wrong security token). Reload the page and try again."), 403

    # ---- Phase 12.9: release readiness -----------------------------------------------------------
    @app.get("/releases")
    def releases_page():
        from cr_watcher.readiness import compute as readiness
        owners = routing_files()[0]
        with Store(state["cfg"].db_path) as st:
            r = readiness(st, state["cfg"], owners)
        return render_template("releases.html", r=r, owners=owners)

    # ---- Phase 12.6: impact page ---------------------------------------------------------------
    @app.get("/impact")
    def impact_page():
        from cr_watcher.impact import DEFAULT_MINUTES, compute
        try:
            minutes = max(1, min(int(request.args.get("minutes", DEFAULT_MINUTES)), 240))
        except ValueError:
            minutes = DEFAULT_MINUTES
        owners = routing_files()[0]
        with Store(state["cfg"].db_path) as st:
            m = compute(st, state["cfg"], owners, minutes)
        return render_template("impact.html", m=m)

    # ---- Phase 11: weekly overview ("This week") ------------------------------------------
    @app.get("/overview")
    @app.get("/overview/<int:run_id>")
    def overview_page(run_id: Optional[int] = None):
        from cr_watcher.narrative import overview, render_section
        with Store(state["cfg"].db_path) as st:
            run_id = run_id or st.latest_run_id("run")
            ov = overview(st, state["cfg"], run_id) if run_id else None
            runs = [r["run_id"] for r in st.db.execute(
                "SELECT run_id FROM run WHERE kind='run' AND finished_at IS NOT NULL ORDER BY run_id DESC LIMIT 12")]
        html = render_section(ov, "") if ov else ""
        return render_template("overview.html", ov=ov, section=html, runs=runs, run_id=run_id)

    # Phase 10 pages (decisions, decision links, My queue, export, outbox)
    from cr_watcher.web import leads
    leads.register(app, state, db, routing_files)

    return app


def serve(cfg: Config, config_path: Optional[Path] = None, host: str = "127.0.0.1", port: int = 8765,
          open_browser: bool = True, offline_sources=None, allow_live: bool = True) -> None:
    app = create_app(cfg, config_path, offline_sources, allow_live, host, port)
    url = f"http://127.0.0.1:{port}/" if host in ("127.0.0.1", "0.0.0.0", "localhost") else f"http://{host}:{port}/"
    print(f"\n  CR watcher UI running at {url}\n  Keep this window open; press Ctrl+C to stop.\n")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # threaded=True: page loads keep working while a run is going on in the background
    app.run(host=host, port=port, threaded=True, use_reloader=False)
