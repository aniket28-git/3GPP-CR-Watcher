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
from cr_watcher.summarize import OVERRIDABLE, OVERRIDE_CHOICES, UE_LAYERS
from cr_watcher.tags import GENERATIONS, LAYERS, TagRules
from cr_watcher.web import queries as q
from cr_watcher.web.jobs import Busy, JobManager

SPEC_RE = re.compile(r"^\d{2}\.\d{3}(-\d+)?$")
VALID_CATS = ["A", "B", "C", "D", "E", "F"]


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
                "tdoc_view": TDOC_VIEW, "tdoc_dl": TDOC_DOWNLOAD, "cr_details": CR_DETAILS}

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
        return render_template("dashboard.html", runs=runs, last_run=last_run, last_any=last_any,
                               total=total, overview=overview, recent=recent, sources=sources,
                               job=state["jobs"].current, live=allow_live)

    # ---- run API -------------------------------------------------------------------------
    @app.post("/api/run")
    def api_run():
        kind = request.form.get("kind", "run")
        if kind not in ("run", "backfill"):
            abort(400)
        try:
            label, path = sources[int(request.form.get("source", 0))]
        except (ValueError, IndexError):
            abort(400)
        try:
            job = state["jobs"].start(kind, state["cfg"], label, path)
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
        resp = Response(html, mimetype="text/html")
        if request.args.get("download"):
            day = run["started_at"][:10]
            resp.headers["Content-Disposition"] = f'attachment; filename="cr-digest-{day}-run{run_id}.html"'
        return resp

    # ---- CR search ---------------------------------------------------------------------------
    @app.get("/crs")
    def crs():
        filters = {k: request.args.get(k, "").strip() for k in
                   ("spec", "release", "category", "wg_status", "tsg_status", "q", "gen", "layer", "feature")}
        page = max(request.args.get("page", 1, type=int), 1)
        con = db()
        try:
            rows, total = q.search_crs(con, filters, page)
            options = {c: q.distinct(con, c) for c in ("spec", "release", "category", "wg_status", "tsg_status")}
            present_gen, present_layer = set(q.tag_values(con, "generation")), set(q.tag_values(con, "layer"))
            options["gen"] = [g for g in GENERATIONS if g in present_gen]
            options["layer"] = [x for x in LAYERS if x in present_layer]
            options["feature"] = q.tag_values(con, "feature")
            tags = q.tags_for(con, [(r["spec"], r["cr_no"], r["rev"]) for r in rows])
            for r in rows:
                r["tags"] = tags.get((r["spec"], r["cr_no"], r["rev"]), {"generation": [], "layer": [], "feature": []})
        finally:
            con.close()
        pages = max((total + q.PAGE_SIZE - 1) // q.PAGE_SIZE, 1)
        args = {k: v for k, v in filters.items() if v}
        return render_template("crs.html", rows=rows, total=total, page=page, pages=pages,
                               filters=filters, options=options, args=args)

    @app.get("/cr/<spec>/<cr_no>")
    def cr_detail(spec: str, cr_no: str):
        con = db()
        try:
            revs, events = q.cr_history(con, spec, cr_no)
            covers = q.covers_for(con, spec, cr_no)      # Phase 7: {rev: cover sheet}
            ai = q.ai_for(con, spec, cr_no)              # Phase 8: {rev: AI view with overrides}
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
                               related=related, tags=tags, covers=covers,
                               readable_revs=[rev for rev, c in covers.items() if c["readable"]],
                               ai=ai, layers=UE_LAYERS, choices=OVERRIDE_CHOICES, rubric=state["cfg"].impact_rubric,
                               who=session.get("who", ""),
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
                               all_cats=VALID_CATS, raw_output_dir=raw_now.get("output_dir", "reports/"))

    @app.errorhandler(404)
    def not_found(_):
        return render_template("message.html", title="Not found", text="That page or CR does not exist."), 404

    @app.errorhandler(403)
    def forbidden(_):
        return render_template("message.html", title="Not allowed",
                               text="The request was refused (missing or wrong security token). Reload the page and try again."), 403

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
