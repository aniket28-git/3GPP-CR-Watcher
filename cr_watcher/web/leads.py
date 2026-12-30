"""Phase 10 pages: decisions, one-click decision links, My queue, Excel export, outbox.

    POST /cr/<spec>/<no>/<rev>/decide   record a decision from the CR page (web or reply)
    GET  /d/<token>                     decision link from an email: shows a confirm page
    POST /d/<token>                     records it (single use; channel "email")
    GET  /queue, /queue/<module>        a lead's work list; POST /queue/<module>/bulk
    GET  /queue/<module>/export.xlsx    the current list as an Excel file
    GET  /outbox[/<run>/<file>]         email previews written in mail.mode: preview

register(app, state, db, routing_files) is called by app.create_app; the three helpers
are the closures defined there (state dict, DB connection, owners/product loader).

Why a decision link opens a confirm page instead of recording on the GET itself:
corporate mail filters (e.g. link scanners) open every link in an email before the reader
does. A GET that recorded the decision would let a scanner decide "Not applicable". One
button press on the opened page keeps it to a single deliberate click.
"""

from __future__ import annotations

import io
import json
from datetime import datetime
from pathlib import Path

from flask import jsonify, Response, abort, flash, redirect, render_template, request, send_file, session, url_for

from cr_watcher import decisions as dec
from cr_watcher.queue import LEVEL_RANK, collect, team_overview
from cr_watcher.store import Store

TABS = {"todo": "To decide", "prefiltered": "Pre-filtered", "decided": "Decided"}
# Phase 12.5: short button texts for deciding from a queue row (full names in the tooltip)
QUICK_LABELS = {"Already implemented": "Implemented", "Needs implementation": "Needs impl.",
                "Not applicable": "N/A", "Monitor": "Monitor"}


def register(app, state, db, routing_files) -> None:

    def store() -> Store:
        return Store(state["cfg"].db_path)

    # ---- decide from the CR page -------------------------------------------------------------------
    @app.post("/cr/<spec>/<cr_no>/<rev>/decide")
    def decide(spec: str, cr_no: str, rev: str):
        f = request.form
        back = redirect(url_for("cr_detail", spec=spec, cr_no=cr_no) + "#decision")
        who = f.get("who", "").strip()[:60]
        channel = f.get("channel", "web") if f.get("channel") in ("web", "reply") else "web"
        try:
            d, detail = dec.check(f.get("decision", ""), f.get("detail", ""))
        except dec.DecisionError as exc:
            flash(str(exc), "warn")
            return back
        if not who:
            flash("Enter your name, so others know who decided.", "warn")
            return back
        with store() as st:
            if not st.crs_by_key([(spec, cr_no, rev)]):
                abort(404)
            st.add_decision((spec, cr_no, rev), d, detail, f.get("comment", "").strip()[:1000], who, channel)
        session["who"] = who
        flash(f"Decision saved: {d}{f' ({detail})' if detail else ''} by {who}"
              f"{' (recorded from a reply)' if channel == 'reply' else ''}.", "ok")
        return back

    # ---- decision links from emails -------------------------------------------------------------------
    def token_info(token: str):
        secret = dec.load_secret(state["cfg"])
        info = dec.read_token(secret, token)          # raises DecisionError
        with store() as st:
            used = st.db.execute("SELECT used_at FROM cr_token_used WHERE token_hash=?",
                                 (dec.token_hash(token),)).fetchone()
            crs = st.crs_by_key([info["key"]])
            decided = st.decisions_for(info["key"][0], info["key"][1])
        if info["key"] not in crs:
            raise dec.DecisionError("this CR is no longer in the database")
        return info, crs[info["key"]], used, decided

    @app.get("/d/<token>")
    def decide_link(token: str):
        try:
            info, cr, used, decided = token_info(token)
        except dec.DecisionError as exc:
            return render_template("message.html", title="Decision link not usable", text=str(exc)), 400
        owners = routing_files()[0]
        lead = owners.lead(info["module"]) if owners else info["module"]
        mine = [d for d in decided if d["rev"] == info["key"][2]]
        return render_template("decide_link.html", token=token, info=info, cr=dict(cr), used=used,
                               current=mine[-1] if mine else None, lead=lead,
                               detail_label=dec.DETAIL_LABEL[info["decision"]])

    @app.post("/d/<token>")
    def decide_link_post(token: str):
        try:
            info, cr, used, _ = token_info(token)
            d, detail = dec.check(info["decision"], request.form.get("detail", ""))
        except dec.DecisionError as exc:
            return render_template("message.html", title="Decision not recorded", text=str(exc)), 400
        who = request.form.get("who", "").strip()[:60] or "lead (email link)"
        with store() as st:
            if not st.use_token(dec.token_hash(token)):
                return render_template("message.html", title="Already used",
                                       text="This decision link was used before. Change the decision on the CR page."), 409
            st.add_decision(info["key"], d, detail, request.form.get("comment", "").strip()[:1000], who, "email")
        flash(f"Thank you – recorded “{d}” for {info['key'][0]} CR {info['key'][1]} rev {info['key'][2]}.", "ok")
        return redirect(url_for("cr_detail", spec=info["key"][0], cr_no=info["key"][1]) + "#decision")

    # ---- My queue ----------------------------------------------------------------------------------------
    def queue_items(module: str):
        owners = routing_files()[0]
        with store() as st:
            items = [i for i in collect(st, owners) if i.owner == module]
        return owners, items

    def filtered(items, tab: str, chips: list[str]):
        if tab == "todo":
            items = [i for i in items if i.to_decide]
        elif tab == "prefiltered":
            items = [i for i in items if i.prefiltered]
        elif tab == "decided":
            items = [i for i in items if i.state["status"] == "decided"]
        for c in chips:
            if c == "High":
                items = [i for i in items if i.level == "High"]
            elif c == "Reopened":
                items = [i for i in items if i.state["status"] == "reopened"]
            elif c == "Revisit":
                items = [i for i in items if i.state["status"] == "revisit"]
            elif c.startswith("gen:"):
                items = [i for i in items if c[4:] in i.tags.get("generation", [])]
            elif c.startswith("feat:"):
                items = [i for i in items if c[5:] in i.tags.get("feature", [])]
        return items

    @app.get("/queue")
    def queue_index():
        owners, _, err = routing_files()
        if owners is None:
            return render_template("message.html", title="Routing not set up", text=err), 400
        with store() as st:
            overview = {o["module"]: o for o in team_overview(collect(st, owners), owners)}
        return render_template("queue_index.html", owners=owners, overview=overview)

    @app.get("/queue/<module>")
    def queue(module: str):
        owners, items = queue_items(module)
        if owners is None or module not in owners.modules:
            abort(404)
        tab = request.args.get("tab", "todo") if request.args.get("tab") in TABS else "todo"
        chips = request.args.getlist("chip")
        shown = filtered(items, tab, chips)
        counts = {
            "todo": sum(i.to_decide for i in items), "high": sum(i.to_decide and i.level == "High" for i in items),
            "prefiltered": sum(i.prefiltered for i in items),
            "decided": sum(i.state["status"] == "decided" for i in items),
            "decided_week": sum(1 for i in items if i.state["decision"] is not None
                                and dec.is_recent(i.state["decision"]["decided_at"])),
            "reopened": sum(i.state["status"] == "reopened" for i in items),
            "revisit": sum(i.state["status"] == "revisit" for i in items),
        }
        # Routing accuracy: of the CRs the rules sent to this module, the share no lead reassigned.
        with store() as st:
            by_rule = [i for i in collect(st, owners) if i.route["auto_owner"] == module]
        moved = sum(1 for i in by_rule if i.route["reassigned"])
        accuracy = round(100 * (len(by_rule) - moved) / len(by_rule)) if by_rule else None
        gens = sorted({g for i in items for g in i.tags.get("generation", []) if g != "multi-RAT"})
        feats = sorted({f for i in items for f in i.tags.get("feature", [])})
        return render_template("queue.html", module=module, owners=owners, items=shown, tab=tab, tabs=TABS,
                               chips=chips, counts=counts, accuracy=accuracy, moved=moved, by_rule=len(by_rule),
                               total=len(items),
                               chip_options=[("High", "High only"), ("Reopened", "Reopened"), ("Revisit", "Revisit due")]
                               + [(f"gen:{g}", g) for g in gens] + [(f"feat:{f}", f) for f in feats], who=session.get("who", ""),
                               decisions=dec.DECISIONS, quick_labels=QUICK_LABELS)

    # ---- Phase 12.5: one decision straight from a queue row (called by static/queue.js) --------------
    @app.post("/queue/<module>/decide")
    def queue_decide(module: str):
        """Save one decision for one CR of this queue; answers JSON so the page updates in place.

        Same rules as the CR page (decisions.check, a name is required, channel "web"); the CR must
        be in this module's queue, so a stale or edited key cannot decide someone else's CR.
        """
        owners, items = queue_items(module)
        if owners is None or module not in owners.modules:
            abort(404)
        f = request.form
        who = f.get("who", "").strip()[:60]
        if not who:
            return jsonify({"ok": False, "error": "Enter your name first (box at the bottom of the queue)."}), 400
        item = next((i for i in items if "|".join(i.key) == f.get("key", "")), None)
        if item is None:
            return jsonify({"ok": False, "error": "This CR is not in this queue any more - reload the page."}), 404
        try:
            d, detail = dec.check(f.get("decision", ""), f.get("detail", ""))
        except dec.DecisionError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        with store() as st:
            st.add_decision(item.key, d, detail, f.get("comment", "").strip()[:1000], who, "web")
        session["who"] = who
        return jsonify({"ok": True, "decision": d, "who": who,
                        "message": f"{item.key[0]} CR {item.key[1]}: {d} ({who})"})

    @app.post("/queue/<module>/bulk")
    def queue_bulk(module: str):
        owners, items = queue_items(module)
        if owners is None or module not in owners.modules:
            abort(404)
        f = request.form
        who = f.get("who", "").strip()[:60]
        action = f.get("action", "")
        back = redirect(url_for("queue", module=module, tab=f.get("tab", "todo")))
        if not who:
            flash("Enter your name first.", "warn")
            return back
        by_key = {"|".join(i.key): i for i in items}
        if action == "confirm_prefiltered":
            chosen = [i for i in items if i.prefiltered]
        else:
            chosen = [by_key[k] for k in f.getlist("sel") if k in by_key]
        if not chosen:
            flash("Select at least one CR.", "warn")
            return back
        with store() as st:
            if action in ("na", "monitor", "confirm_prefiltered"):
                d = "Monitor" if action == "monitor" else "Not applicable"
                for i in chosen:
                    detail = i.route["reason"] if action == "confirm_prefiltered" else ""
                    st.add_decision(i.key, d, detail, f.get("comment", "").strip()[:1000], who, "web")
                flash(f"{len(chosen)} CR{'s' if len(chosen) != 1 else ''} marked {d}.", "ok")
            elif action == "reassign":
                new = f.get("owner", "")
                if new not in owners.modules:
                    flash("Choose a module to reassign to.", "warn")
                    return back
                for i in chosen:
                    st.add_override(i.key, "owner", i.owner, new, who, f.get("comment", "").strip()[:500])
                flash(f"{len(chosen)} CR{'s' if len(chosen) != 1 else ''} reassigned to {owners.lead(new)}.", "ok")
            else:
                abort(400)
        session["who"] = who
        return back

    @app.get("/queue/<module>/export.xlsx")
    def queue_export(module: str):
        owners, items = queue_items(module)
        if owners is None or module not in owners.modules:
            abort(404)
        tab = request.args.get("tab", "todo") if request.args.get("tab") in TABS else "todo"
        rows = filtered(items, tab, request.args.getlist("chip"))
        header = ["Impact", "Spec", "CR", "Rev", "Cat", "Release", "Title", "Generation", "Layers", "Features",
                  "AI summary", "Suggested action", "Effort", "WG TDoc", "WG status", "TSG status", "Owner",
                  "Routed by", "Pre-filtered", "Decision", "Detail", "Decided by", "Decided at", "Card"]
        base = state["cfg"].mail_opt("base_url").rstrip("/")
        data = []
        for i in rows:
            d = i.state["decision"]
            data.append([i.level or "not rated", i.key[0], i.key[1], i.key[2], i.cr["category"], i.cr["release"],
                         i.cr["title"], ", ".join(i.tags.get("generation", [])), ", ".join(i.tags.get("layer", [])),
                         ", ".join(i.tags.get("feature", [])), (i.ai or {}).get("summary", ""),
                         ((i.ai or {}).get("action") or {}).get("value", ""), ((i.ai or {}).get("effort") or {}).get("value", ""),
                         i.cr["wg_doc"], i.cr["wg_status"], i.cr["tsg_status"], i.route.get("owner_lead", i.owner),
                         i.route["rule_id"], i.route["reason"] if i.route["prefiltered"] else "",
                         d["decision"] if d else "", d["detail"] if d else "", d["decided_by"] if d else "",
                         d["decided_at"][:16].replace("T", " ") if d else "", f"{base}/cr/{i.key[0]}/{i.key[1]}"])
        name = f"cr-queue-{module}-{tab}-{datetime.now():%Y%m%d}"
        try:
            from openpyxl import Workbook               # optional: requirements.txt installs it
            from openpyxl.styles import Font
        except ImportError:                              # fall back to CSV rather than failing
            import csv
            buf = io.StringIO()
            csv.writer(buf).writerows([header] + data)
            return Response(buf.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
        wb = Workbook()
        ws = wb.active
        ws.title = "Queue"
        ws.append(header)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in data:
            ws.append(r)
        ws.freeze_panes = "A2"
        for col, width in zip("ABCDEFGHIJKLMNOPQRSTUVWX", [10, 8, 7, 5, 5, 8, 50, 12, 14, 14, 60, 22, 7, 13, 12, 12, 16, 28, 22, 20, 18, 14, 16, 40]):
            ws.column_dimensions[col].width = width
        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        return send_file(out, as_attachment=True, download_name=f"{name}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    # ---- outbox (email previews) ------------------------------------------------------------------
    @app.get("/outbox")
    def outbox():
        root = state["cfg"].outbox_dir
        runs = []
        if root.exists():
            for d in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
                runs.append({"name": d.name, "files": sorted(f.name for f in d.glob("*.html")),
                             "emls": {f.name for f in d.glob("*.eml")}})
        with store() as st:
            log = [dict(r) for r in st.db.execute("SELECT * FROM cr_mail ORDER BY id DESC LIMIT 60")]
        return render_template("outbox.html", runs=runs, log=log, mode=state["cfg"].mail_opt("mode"), root=root)

    @app.get("/outbox/<run>/<name>")
    def outbox_file(run: str, name: str):
        root = state["cfg"].outbox_dir.resolve()
        path = (root / run / name).resolve()
        # only .html files inside the outbox folder (no "../" tricks)
        if root not in path.parents or path.suffix not in (".html", ".eml") or not path.exists():
            abort(404)
        if path.suffix == ".eml":   # Phase 12.11: the email itself, opens in Outlook
            resp = Response(path.read_bytes(), mimetype="message/rfc822")
        else:
            resp = Response(path.read_text(encoding="utf-8"), mimetype="text/html")
        if path.suffix == ".eml" or request.args.get("download"):
            resp.headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
        return resp
