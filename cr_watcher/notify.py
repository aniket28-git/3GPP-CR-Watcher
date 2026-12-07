"""Phase 10: emails to module leads.

After each run (service.weekly_run -> notify_run):

  weekly    one email per lead with ONLY their new CRs / revisions of this run:
            High first (AI summary + 4 decision links), then Medium and not-yet-rated
            (one line each), then a count of Low / None and pre-filtered ones
  high      one email per High CR, the same day, to the owner (cc the leads to notify)
  reminder  one per lead, listing CRs still undecided `reminder_days` after they were
            first emailed. Each CR revision is reminded exactly once.
  owner     the tool owner (mail.owner_email): open items per team + what was sent

mail.mode:
  preview   (default) nothing is sent; each email is written to reports/outbox/run<N>/
            as .eml (opens in Outlook) and .html (opens in a browser, or Outbox page in the UI)
  smtp      sent through mail.host:port with STARTTLS; login from env variables

mail.decision_mode:
  links     each High CR has 4 one-click decision links (signed, single use, 30 days).
            Leads must be able to reach mail.base_url (not possible while the UI runs at
            127.0.0.1 on one laptop: that needs hosting, Phase 13)
  reply     emails say "reply with ALREADY, NEEDS, NA or MONITOR"; the tool owner records
            the answer on the CR page (channel "reply")
"""

from __future__ import annotations

import html
import logging
import os
import re
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Callable, Optional

from cr_watcher import decisions as dec
from cr_watcher.queue import QueueItem, collect, team_overview
from cr_watcher.routing import Owners, RoutingError, load_owners

log = logging.getLogger(__name__)

# ---- small HTML helpers (inline styles: mail clients ignore <style> blocks) -----------------

E = html.escape
CHIP = {"High": ("#fee2e2", "#991b1b"), "Medium": ("#fef3c7", "#92400e"), "Low": ("#f1f5f9", "#475569"),
        "None": ("#f8fafc", "#94a3b8"), "": ("#ede9fe", "#5b21b6")}
FONT = "font-family:Segoe UI,Arial,sans-serif;"


def chip(level: str) -> str:
    bg, fg = CHIP.get(level, CHIP[""])
    return (f'<span style="display:inline-block;padding:1px 8px;border-radius:999px;font-size:11.5px;'
            f'font-weight:700;background:{bg};color:{fg}">{E(level or "Not rated")}</span>')


def page(subject: str, to: str, body: str) -> str:
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{E(subject)}</title></head>'
            f'<body style="margin:0;background:#e9edf2;{FONT}color:#1f2937">'
            f'<div style="max-width:720px;margin:0 auto;padding:20px">'
            f'<div style="background:#fff;border:1px solid #d5dbe3;border-radius:10px;padding:22px">'
            f'{body}</div></div></body></html>')


FOOTER = ('<p style="margin:20px 0 0;padding-top:14px;border-top:1px solid #edf0f4;font-size:12px;color:#64748b;'
          'line-height:1.55">Summaries, impact ratings and suggested actions are AI-generated from public 3GPP '
          'documents &ndash; check the CR before deciding. Facts (numbers, status, meetings) come from '
          'portal.3gpp.org. Undecided CRs get one reminder after {days} days.</p>')


# ---- what goes into an email ------------------------------------------------------------------

@dataclass
class Mail:
    kind: str                      # weekly | high | reminder | owner
    module: Optional[str]
    to: str
    cc: list[str]
    subject: str
    html: str
    text: str
    keys: list = field(default_factory=list)


class Links:
    """Builds the URLs and decision instructions used in emails."""

    def __init__(self, cfg, owners: Owners):
        self.base = cfg.mail_opt("base_url").rstrip("/")
        self.mode = cfg.mail_opt("decision_mode")
        self.days = int(cfg.mail_opt("token_days"))
        self.secret = dec.load_secret(cfg) if self.mode == "links" else b""
        self.owners = owners

    def card(self, it: QueueItem) -> str:
        return f"{self.base}/cr/{it.key[0]}/{it.key[1]}"

    def queue(self, module: str) -> str:
        return f"{self.base}/queue/{module}"

    def decide_html(self, it: QueueItem) -> str:
        if self.mode == "reply":
            ref = f"{it.key[0]} CR {it.key[1]} rev {it.key[2]}"
            return (f'<span style="display:block;margin-top:6px;font-size:12.5px;color:#64748b">Decide: reply with '
                    f'<strong>ALREADY</strong>, <strong>NEEDS</strong>, <strong>NA</strong> or <strong>MONITOR</strong> '
                    f'and &ldquo;{E(ref)}&rdquo;</span>')
        links = []
        for d in dec.DECISIONS:
            tok = dec.make_token(self.secret, it.key, d, it.owner, self.days)
            links.append(f'<a href="{self.base}/d/{tok}" style="margin-right:12px;font-weight:600;color:#1d4ed8">{d}</a>')
        return f'<span style="display:block;margin-top:6px;font-size:12.5px;color:#64748b">Decide: {"".join(links)}</span>'

    def decide_text(self, it: QueueItem) -> str:
        if self.mode == "reply":
            return f"   Decide: reply with ALREADY, NEEDS, NA or MONITOR and \"{it.label}\""
        return f"   Decide on the card: {self.card(it)}"


def _tags_line(it: QueueItem) -> str:
    parts = it.tags.get("generation", []) + it.tags.get("feature", [])
    layers = ", ".join(it.tags.get("layer", []))
    return " · ".join(parts) + (f" · {layers}" if layers else "")


def _high_block(it: QueueItem, links: Links) -> str:
    summary = (it.ai or {}).get("summary") or ""
    action = ((it.ai or {}).get("action") or {}).get("value") or ""
    note = ""
    if it.state["status"] == "reopened":
        p = it.state["previous"]
        note = (f'<br><span style="color:#92400e">Reopened: rev {E(p["rev"])} was decided '
                f'&ldquo;{E(p["decision"])}&rdquo; by {E(p["decided_by"])}; this is a new revision.</span>')
    disc = getattr(it, "discussion", "")          # Phase 12: one line of "who said what"
    if disc:
        note += f'<br><span style="color:#0f172a"><strong>Discussion:</strong> {E(disc)}</span>'
    return (f'<div style="border-top:1px solid #edf0f4;padding:12px 0;font-size:13.5px;line-height:1.5">'
            f'{chip(it.level)} <strong>{E(it.label)}</strong> · {E(_tags_line(it))}<br>{E(it.cr["title"])}'
            f'{note}<br><span style="color:#475569">{E(summary)}'
            f'{(" Suggested: " + E(action) + ".") if action else ""}</span> '
            f'<a href="{links.card(it)}" style="color:#1d4ed8">Open card</a>{links.decide_html(it)}</div>')


def _line(it: QueueItem, links: Links) -> str:
    # Not-yet-rated CRs (no AI result) also get the decision links: their impact is unknown,
    # and without an LLM every CR is unrated, so the lead must still be able to decide.
    decide = links.decide_html(it) if not it.level else ""
    return (f'<div style="border-top:1px solid #edf0f4;padding:10px 0;font-size:13.5px">{chip(it.level)} '
            f'<strong>{E(it.label)}</strong> · {E(_tags_line(it))} &mdash; {E(it.cr["title"])} · '
            f'<a href="{links.card(it)}" style="color:#1d4ed8">Open</a>{decide}</div>')


def weekly_mail(module: str, items: list[QueueItem], owners: Owners, links: Links, run_date: str,
                reminder_days: int) -> Mail:
    """One lead's weekly email (items = this run's CRs routed to the module)."""
    todo = [i for i in items if not i.prefiltered and i.state["status"] != "decided"]
    pre = [i for i in items if i.prefiltered]
    high = [i for i in todo if i.level == "High"]
    mid = [i for i in todo if i.level in ("Medium", "")]
    low = [i for i in todo if i.level in ("Low", "None")]
    lead = owners.lead(module)
    subject = (f"[CR Watcher] {lead}: {len(todo)} CR{'s' if len(todo) != 1 else ''} to decide"
               f"{f', {len(high)} High' if high else ''} · week of {run_date}")
    b = [f'<h1 style="margin:0 0 8px;font-size:21px;color:#0f172a">{len(todo)} CRs need your decision this week</h1>',
         f'<p style="margin:0 0 16px;font-size:14px;line-height:1.55;color:#475569">{len(high)} High, '
         f'{len(mid)} Medium or not yet rated, {len(low)} Low. {len(pre)} more were pre-filtered as not applicable '
         f'&ndash; confirm them in your queue.</p>',
         f'<a href="{links.queue(module)}" style="display:inline-block;background:#1d4ed8;color:#fff;padding:12px 20px;'
         f'border-radius:6px;font-weight:600;font-size:14px;margin-bottom:18px;text-decoration:none">Open my queue</a>']
    t = [subject, "", f"{len(todo)} CRs need your decision this week ({len(high)} High). Queue: {links.queue(module)}", ""]
    if high:
        b.append('<h2 style="margin:6px 0 2px;font-size:14px;color:#991b1b">High impact</h2>')
        b += [_high_block(i, links) for i in high]
        t += ["HIGH IMPACT"] + [f" * {i.label}: {i.cr['title']}\n   {(i.ai or {}).get('summary') or ''}\n"
                                f"{links.decide_text(i)}" for i in high] + [""]
    if mid:
        b.append('<h2 style="margin:18px 0 2px;font-size:14px;color:#92400e">Medium and not yet rated</h2>')
        b += [_line(i, links) for i in mid]
        t += ["MEDIUM / NOT YET RATED"] + [f" * {i.label}: {i.cr['title']} - {links.card(i)}" for i in mid] + [""]
    if low or pre:
        b.append(f'<p style="margin:14px 0 0;font-size:13.5px;color:#64748b">Also: {len(low)} Low or no-impact CRs and '
                 f'{len(pre)} pre-filtered &mdash; <a href="{links.queue(module)}" style="color:#1d4ed8">see all in your queue</a>.</p>')
        t.append(f"Also {len(low)} Low and {len(pre)} pre-filtered: {links.queue(module)}")
    b.append(FOOTER.format(days=reminder_days))
    email = (owners.modules.get(module) or {}).get("email", "")
    return Mail("weekly", module, email, [], subject, page(subject, email, "".join(b)), "\n".join(t), [i.key for i in items])


def high_mail(it: QueueItem, owners: Owners, links: Links, reminder_days: int) -> Mail:
    """Same-day email for one High CR: to the owner, cc the leads to notify."""
    email = (owners.modules.get(it.owner) or {}).get("email", "")
    cc = [(owners.modules.get(n) or {}).get("email", "") for n in it.route.get("notify", [])]
    subject = f"[CR Watcher] High impact: {it.label} – {it.cr['title']}"[:180]
    body = (f'<h1 style="margin:0 0 8px;font-size:19px;color:#991b1b">High impact CR for {E(owners.lead(it.owner))}</h1>'
            + _high_block(it, links) + FOOTER.format(days=reminder_days))
    text = f"{subject}\n\n{(it.ai or {}).get('summary') or ''}\n{links.card(it)}\n{links.decide_text(it)}"
    return Mail("high", it.owner, email, [c for c in cc if c], subject, page(subject, email, body), text, [it.key])


def reminder_mail(module: str, items: list[QueueItem], owners: Owners, links: Links, days: int) -> Mail:
    email = (owners.modules.get(module) or {}).get("email", "")
    subject = f"[CR Watcher] Reminder: {len(items)} CR{'s' if len(items) != 1 else ''} still undecided"
    body = (f'<h1 style="margin:0 0 8px;font-size:19px;color:#0f172a">Still waiting for your decision</h1>'
            f'<p style="margin:0 0 12px;font-size:14px;color:#475569">These CRs were sent to you more than {days} days ago. '
            f'This is the only reminder.</p>' + "".join(_high_block(i, links) for i in items) + FOOTER.format(days=days))
    text = subject + "\n\n" + "\n".join(f" * {i.label}: {i.cr['title']}\n{links.decide_text(i)}" for i in items)
    return Mail("reminder", module, email, [], subject, page(subject, email, body), text, [i.key for i in items])


def revisit_mail(module: str, items: list[QueueItem], owners: Owners, links: Links, days: int) -> Mail:
    """Phase 12.7: "Monitor" CRs whose revisit date has come, back to the lead who owns them."""
    email = (owners.modules.get(module) or {}).get("email", "")
    n = len(items)
    subject = f"[CR Watcher] Revisit: {n} monitored CR{'s' if n != 1 else ''} due for a decision"
    notes = "".join(
        f'<p style="margin:0 0 4px;font-size:13px;color:#9a3412">{E(i.label)}: “Monitor” by '
        f'{E(i.state["decision"]["decided_by"])}, revisit date {E(i.state["decision"]["detail"])}'
        + (f' – “{E(i.state["decision"]["comment"])}”' if i.state["decision"]["comment"] else "") + "</p>"
        for i in items)
    body = (f'<h1 style="margin:0 0 8px;font-size:19px;color:#0f172a">Time to look again</h1>'
            f'<p style="margin:0 0 12px;font-size:14px;color:#475569">You chose “Monitor” for these CRs with a revisit '
            f'date that has now come. Check what changed and decide again; choose Monitor with a new date to keep '
            f'watching.</p>' + notes + "".join(_high_block(i, links) for i in items) + FOOTER.format(days=days))
    text = subject + "\n\n" + "\n".join(
        f" * {i.label} (revisit {i.state['decision']['detail']}): {i.cr['title']}\n{links.decide_text(i)}" for i in items)
    # keys carry the revisit date as a 4th element, so a later Monitor with a new date is mailed again
    keys = [(*i.key, i.state["decision"]["detail"]) for i in items]
    return Mail("revisit", module, email, [], subject, page(subject, email, body), text, keys)


def _revisits_mailed(store) -> set:
    """{(spec, cr_no, rev, revisit date)} already mailed (kind 'revisit' in the mail log)."""
    import json
    done = set()
    for r in store.db.execute("SELECT keys FROM cr_mail WHERE kind='revisit'"):
        done.update(tuple(k) for k in json.loads(r["keys"] or "[]") if len(k) == 4)
    return done


def revisits_due(store, items: list[QueueItem]) -> dict[str, list[QueueItem]]:
    """{module: [items]} whose Monitor revisit date has come and that were not mailed for that date yet."""
    done = _revisits_mailed(store)
    due: dict[str, list[QueueItem]] = {}
    for it in items:
        if it.state["status"] == "revisit" and (*it.key, it.state["decision"]["detail"]) not in done:
            due.setdefault(it.owner, []).append(it)
    return due


def send_revisits(store, cfg, smtp_factory=None) -> NotifyStats:
    """Only the revisit emails (for the daily task / Maintenance button): no fetch, no weekly mails."""
    stats = NotifyStats()
    try:
        owners = load_owners(cfg.owners_file)
    except RoutingError as exc:
        stats.error = f"routing not set up ({exc})"
        return stats
    links = Links(cfg, owners)
    d = Deliverer(cfg, None, smtp_factory)
    days = int(cfg.mail_opt("reminder_days"))
    try:
        for module, mine in revisits_due(store, collect(store, owners)).items():
            m = revisit_mail(module, mine, owners, links, days)
            if not m.to:
                log.warning("no email address for %s - skipped", module)
                continue
            path = d.deliver(m)
            store.log_mail(None, m.kind, m.module, m.to, "", m.subject, m.keys, path, d.mode)
            stats.revisits += 1
    except Exception as exc:  # noqa: BLE001 - mail problems must not fail the caller
        stats.error = f"{type(exc).__name__}: {exc}"
        log.exception("revisit emails failed")
    if d.mode != "smtp" and stats.revisits:
        stats.folder = str(d.folder)
    return stats


def owner_mail(to: str, overview: list[dict], sent: list[Mail], run_date: str, base: str,
               overview_html: str = "") -> Mail:
    subject = f"[CR Watcher] Open items per team · {run_date}"
    rows = "".join(f'<tr><td style="padding:6px 10px;border-top:1px solid #edf0f4">{E(o["lead"])}</td>'
                   f'<td style="padding:6px 10px;border-top:1px solid #edf0f4;text-align:right">{o["to_decide"]}</td>'
                   f'<td style="padding:6px 10px;border-top:1px solid #edf0f4;text-align:right;color:#991b1b">{o["high"]}</td>'
                   f'<td style="padding:6px 10px;border-top:1px solid #edf0f4;text-align:right">{o["reopened"]}</td>'
                   f'<td style="padding:6px 10px;border-top:1px solid #edf0f4;text-align:right">{o["prefiltered"]}</td>'
                   f'<td style="padding:6px 10px;border-top:1px solid #edf0f4;text-align:right">{o["decided_week"]}</td></tr>'
                   for o in overview)
    body = (overview_html + '<hr style="border:0;border-top:1px solid #e5e9ef;margin:18px 0">' if overview_html else "") + (
            f'<h1 style="margin:0 0 8px;font-size:19px;color:#0f172a">Open items per team</h1>'
            f'<table style="border-collapse:collapse;font-size:13.5px"><tr style="color:#556070;font-size:12px">'
            f'<th style="text-align:left;padding:6px 10px">Team</th><th style="padding:6px 10px">To decide</th>'
            f'<th style="padding:6px 10px">High</th><th style="padding:6px 10px">Reopened</th>'
            f'<th style="padding:6px 10px">Pre-filtered</th><th style="padding:6px 10px">Decided (7 days)</th></tr>{rows}</table>'
            f'<p style="margin:16px 0 0;font-size:13.5px;color:#475569">Emails this run: '
            f'{E(", ".join(f"{m.kind} → {m.to}" for m in sent) or "none")}.</p>'
            f'<p style="font-size:13.5px"><a href="{base}/" style="color:#1d4ed8">Open the dashboard</a></p>')
    text = subject + "\n\n" + "\n".join(f"{o['lead']}: {o['to_decide']} to decide ({o['high']} High), "
                                         f"{o['reopened']} reopened, {o['prefiltered']} pre-filtered" for o in overview)
    return Mail("owner", None, to, [], subject, page(subject, to, body), text, [])


# ---- delivery ---------------------------------------------------------------------------------

def to_message(m: Mail, sender: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, m.to, m.subject
    if m.cc:
        msg["Cc"] = ", ".join(m.cc)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="cr-watcher.local")
    msg.set_content(m.text)                      # plain-text part
    msg.add_alternative(m.html, subtype="html")  # HTML part (what mail clients show)
    return msg


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:80]


class Deliverer:
    """Writes preview files, or sends through SMTP. `smtp_factory` lets tests use a fake server."""

    def __init__(self, cfg, run_id: Optional[int], smtp_factory: Optional[Callable] = None):
        self.cfg, self.run_id = cfg, run_id
        self.mode = cfg.mail_opt("mode")
        self.sender = cfg.mail_opt("from")
        self.folder = cfg.outbox_dir / (f"run{run_id}" if run_id else datetime.now().strftime("manual-%Y%m%d-%H%M%S"))
        self.smtp_factory = smtp_factory or smtplib.SMTP
        self.count = 0

    def deliver(self, m: Mail) -> str:
        """Returns the preview path, or "smtp"."""
        msg = to_message(m, self.sender)
        self.count += 1
        if self.mode != "smtp":
            self.folder.mkdir(parents=True, exist_ok=True)
            stem = f"{self.count:02d}-{m.kind}-{_safe(m.module or 'owner')}"
            if m.kind == "high" and m.keys:
                stem += "-" + _safe("-".join(m.keys[0]))
            (self.folder / f"{stem}.eml").write_bytes(bytes(msg))
            (self.folder / f"{stem}.html").write_text(m.html, encoding="utf-8")
            return str(self.folder / f"{stem}.html")
        host, port = self.cfg.mail_opt("host"), int(self.cfg.mail_opt("port"))
        if not host:
            raise RuntimeError("mail.mode is smtp but mail.host is empty")
        with self.smtp_factory(host, port, timeout=30) as s:
            if self.cfg.mail_opt("starttls"):
                s.starttls()
            user = os.environ.get(self.cfg.mail_opt("username_env") or "", "")
            if user:
                s.login(user, os.environ.get(self.cfg.mail_opt("password_env") or "", ""))
            s.send_message(msg)
        return "smtp"


# ---- the run-level step --------------------------------------------------------------------------

@dataclass
class NotifyStats:
    weekly: int = 0
    high: int = 0
    reminders: int = 0
    revisits: int = 0               # Phase 12.7: Monitor revisit date reached
    owner: int = 0
    folder: str = ""
    error: str = ""

    @property
    def summary_line(self) -> str:
        if self.error:
            return f"Emails: skipped - {self.error}"
        where = f" (preview files in {self.folder})" if self.folder else ""
        return (f"Emails: {self.weekly} weekly, {self.high} High, {self.reminders} reminder, {self.revisits} revisit, "
                f"{self.owner} owner{where}")


def _first_mailed(store) -> dict:
    """{(spec, cr_no, rev): (first weekly/high mail time, reminded?)} from the mail log."""
    import json
    out: dict = {}
    for r in store.db.execute("SELECT kind, keys, created_at FROM cr_mail ORDER BY id"):
        for k in json.loads(r["keys"] or "[]"):
            k = tuple(k)
            first, reminded = out.get(k, (None, False))
            if r["kind"] in ("weekly", "high") and first is None:
                first = r["created_at"]
            if r["kind"] == "reminder":
                reminded = True
            out[k] = (first, reminded)
    return out


def notify_run(store, cfg, run_id: Optional[int], new_keys: list, smtp_factory=None,
               now: Optional[datetime] = None) -> NotifyStats:
    """Build and deliver this run's emails. Never raises: problems become stats.error."""
    stats = NotifyStats()
    try:
        owners = load_owners(cfg.owners_file)
    except RoutingError as exc:
        stats.error = f"routing not set up ({exc})"
        return stats
    links = Links(cfg, owners)
    d = Deliverer(cfg, run_id, smtp_factory)
    days = int(cfg.mail_opt("reminder_days"))
    now = now or datetime.now(timezone.utc)
    run_date = now.astimezone().strftime("%d %b %Y")
    items = collect(store, owners)
    from cr_watcher.discussions import discussion_view, headline
    disc = {(r["spec"], r["cr_no"], r["rev"]): r for r in store.db.execute("SELECT * FROM cr_discussion")}
    for it in items:                              # attach the Phase 12 one-liner (High CRs show it)
        it.discussion = headline(discussion_view(disc.get(it.key)))
    new = set(map(tuple, new_keys))
    sent: list[Mail] = []

    def send(m: Mail) -> None:
        if not m.to:
            log.warning("no email address for %s - skipped", m.module)
            return
        path = d.deliver(m)
        store.log_mail(run_id, m.kind, m.module, m.to, ", ".join(m.cc), m.subject, m.keys, path, d.mode)
        sent.append(m)

    try:
        # 1. weekly email per lead: only this run's new CRs / revisions
        by_module: dict[str, list[QueueItem]] = {}
        for it in items:
            if it.key in new:
                by_module.setdefault(it.owner, []).append(it)
        for module, mine in by_module.items():
            send(weekly_mail(module, mine, owners, links, run_date, days))
            stats.weekly += 1
            # 2. same-day email for each High CR to decide
            for it in mine:
                if it.level == "High" and it.to_decide:
                    send(high_mail(it, owners, links, days))
                    stats.high += 1
        # 3. reminders: emailed >= `days` ago, still undecided, never reminded
        mailed = _first_mailed(store)
        due: dict[str, list[QueueItem]] = {}
        for it in items:
            first, reminded = mailed.get(it.key, (None, False))
            if (first and not reminded and it.to_decide and it.key not in new
                    and now - datetime.fromisoformat(first) >= timedelta(days=days)):
                due.setdefault(it.owner, []).append(it)
        for module, mine in due.items():
            send(reminder_mail(module, mine, owners, links, days))
            stats.reminders += 1
        # 3b. Phase 12.7: Monitor decisions whose revisit date has come (once per date)
        for module, mine in revisits_due(store, items).items():
            send(revisit_mail(module, mine, owners, links, days))
            stats.revisits += 1
        # 4. the tool owner's overview
        owner_to = cfg.mail_opt("owner_email")
        if owner_to:
            ov_html = ""
            if run_id is not None:            # Phase 11: the weekly overview at the top
                from cr_watcher.narrative import overview, render_section
                ov = overview(store, cfg, run_id)
                if ov and ov["headline"]["crs"]:
                    ov_html = render_section(ov, links.base)
            send(owner_mail(owner_to, team_overview(items, owners), list(sent), run_date, links.base, ov_html))
            stats.owner += 1
    except Exception as exc:  # noqa: BLE001 - mail problems must not fail the run
        stats.error = f"{type(exc).__name__}: {exc}"
        log.exception("emails failed")
    if d.mode != "smtp" and sent:
        stats.folder = str(d.folder)
    return stats
