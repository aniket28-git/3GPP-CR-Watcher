"""Phase 10 tests: lead emails, decision links, decisions, reminders, reopening, queue, outbox.

All emails go to preview files or a fake SMTP class - never real mail.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest

from cr_watcher import decisions as dec
from cr_watcher import notify as nt
from cr_watcher import routing as rt
from cr_watcher import summarize as sm
from cr_watcher.parse import RECORD_FIELDS, CrRecord
from cr_watcher.queue import collect
from cr_watcher.store import Store
from cr_watcher.tags import TagRules

HOST = {"base_url": "http://127.0.0.1:8765"}


def ai_result(level: str) -> sm.AiResult:
    impact = {layer: sm.LayerImpact("None", "-") for layer in sm.UE_LAYERS}
    if level:
        impact["RRC"] = sm.LayerImpact(level, "changes an RRC procedure")
    return sm.AiResult(summary=f"A {level or 'plain'} change explained in two lines.", impact=impact,
                       action="Needs implementation", effort="M", confidence="High")


def setup_crs(cfg, rows):
    """rows: (spec, cr_no, rev, title, AI level or None). Stores, tags, AI rows and routes them."""
    recs = []
    for spec, cr_no, rev, title, _ in rows:
        v = {k: "" for k in RECORD_FIELDS}
        v.update(spec=spec, cr_no=cr_no, rev=rev, category="F", release="Rel-19", title=title, wg_doc=f"R2-{cr_no}{rev}")
        recs.append(CrRecord(**v))
    with Store(cfg.db_path) as st:
        st.upsert(recs)
        st.replace_rule_tags(recs, TagRules({}))
        for (spec, cr_no, rev, _, level), r in zip(rows, recs):
            if level is not None:
                st.save_ai(r.key, "ok", ai_result(level), model="fake", prompt_version="t", input_hash="h")
        rt.route_all(st, cfg, [r.key for r in recs])
    return [r.key for r in recs]


ROWS = [("38.331", "100", "-", "RRC thing", "Medium"),         # rrc_nr, Medium
        ("38.331", "101", "-", "Big RRC change", "High"),      # rrc_nr, High
        ("38.331", "102", "-", "NTN timer fix", "Low"),        # ntn (feature rule), notify rrc_nr + l2
        ("24.501", "200", "-", "NAS cause fix", "High"),       # nas, High
        ("38.331", "103", "-", "Sidelink only", "Medium")]     # rrc_nr, pre-filtered (Sidelink: no)


def run_notify(cfg, keys, **kw):
    with Store(cfg.db_path) as st:
        return nt.notify_run(st, cfg, 1, keys, **kw)


def outbox_files(cfg, run="run1"):
    return {p.name: p.read_text(encoding="utf-8") for p in (cfg.outbox_dir / run).glob("*.html")}


# ---- weekly email content ----------------------------------------------------------------------

def test_weekly_email_per_lead_only_their_crs_high_first(cfg):
    keys = setup_crs(cfg, ROWS)
    stats = run_notify(cfg, keys)
    assert (stats.weekly, stats.high) == (3, 2)                     # rrc_nr, ntn, nas; CR 101 + CR 200
    files = outbox_files(cfg)
    rrc = next(t for n, t in files.items() if "weekly-rrc_nr" in n)
    assert "38.331 CR 101" in rrc and "38.331 CR 100" in rrc
    assert rrc.index("38.331 CR 101") < rrc.index("38.331 CR 100")   # High first
    assert "24.501 CR 200" not in rrc and "38.331 CR 102" not in rrc  # only their CRs
    assert "1 more were pre-filtered" in rrc and "38.331 CR 103" not in rrc
    assert rrc.count("/d/") == 4                                      # 4 decision links, High CR only
    assert "AI-generated" in rrc


def test_high_email_same_day_with_cc(cfg):
    keys = setup_crs(cfg, ROWS)
    with Store(cfg.db_path) as st:
        st.add_override(("38.331", "101", "-"), "owner", "rrc_nr", "ntn", "P")   # now owned by ntn
    run_notify(cfg, keys)
    with Store(cfg.db_path) as st:
        highs = [dict(r) for r in st.db.execute("SELECT * FROM cr_mail WHERE kind='high' ORDER BY id")]
    assert sorted(h["to_addr"] for h in highs) == ["nas.lead@example.com", "ntn.lead@example.com"]
    ntn = next(h for h in highs if h["to_addr"].startswith("ntn"))
    assert ntn["cc"] == ""               # reassigned: the spec rule that fired had no notify list


def test_high_email_cc_notify_leads(cfg):
    keys = setup_crs(cfg, [("38.331", "300", "-", "NTN validity timer", "High")])
    run_notify(cfg, keys)
    with Store(cfg.db_path) as st:
        h = st.db.execute("SELECT * FROM cr_mail WHERE kind='high'").fetchone()
    assert h["to_addr"] == "ntn.lead@example.com"
    assert h["cc"] == "rrc-nr.lead@example.com, l2.lead@example.com"


def test_reply_mode_has_no_links(cfg):
    cfg.mail = {"decision_mode": "reply"}
    keys = setup_crs(cfg, ROWS)
    run_notify(cfg, keys)
    rrc = next(t for n, t in outbox_files(cfg).items() if "weekly-rrc_nr" in n)
    assert "/d/" not in rrc and "<strong>ALREADY</strong>, <strong>NEEDS</strong>" in rrc


def test_owner_email_lists_open_items(cfg):
    cfg.mail = {"owner_email": "aniket@example.com"}
    keys = setup_crs(cfg, ROWS)
    assert run_notify(cfg, keys).owner == 1
    owner = next(t for n, t in outbox_files(cfg).items() if "owner" in n)
    assert "Open items per team" in owner and "[NAS lead]" in owner


def test_eml_files_are_real_mime(cfg):
    keys = setup_crs(cfg, ROWS)
    run_notify(cfg, keys)
    eml = next((cfg.outbox_dir / "run1").glob("*weekly-nas*.eml")).read_bytes()
    from email import message_from_bytes
    m = message_from_bytes(eml)
    assert m["To"] == "nas.lead@example.com" and m.is_multipart()
    assert {p.get_content_type() for p in m.walk()} >= {"text/plain", "text/html"}


class FakeSMTP:
    sent, calls = [], []

    def __init__(self, host, port, timeout=None):
        FakeSMTP.calls.append(("connect", host, port))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        FakeSMTP.calls.append(("starttls",))

    def login(self, user, pw):
        FakeSMTP.calls.append(("login", user, pw))

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


def test_smtp_mode_with_fake_server(cfg, monkeypatch):
    FakeSMTP.sent, FakeSMTP.calls = [], []
    monkeypatch.setenv("CRW_SMTP_USER", "svc")
    monkeypatch.setenv("CRW_SMTP_PW", "pw")
    cfg.mail = {"mode": "smtp", "host": "smtp.example.com", "port": 587,
                "username_env": "CRW_SMTP_USER", "password_env": "CRW_SMTP_PW"}
    keys = setup_crs(cfg, ROWS)
    stats = run_notify(cfg, keys, smtp_factory=FakeSMTP)
    assert len(FakeSMTP.sent) == stats.weekly + stats.high == 5
    assert ("starttls",) in FakeSMTP.calls and ("login", "svc", "pw") in FakeSMTP.calls
    assert not cfg.outbox_dir.exists()                             # nothing written in smtp mode


def test_mail_problem_does_not_fail(cfg):
    cfg.mail = {"mode": "smtp", "host": ""}
    keys = setup_crs(cfg, ROWS)
    assert "mail.host is empty" in run_notify(cfg, keys).error


# ---- tokens -----------------------------------------------------------------------------------

def test_token_sign_verify_expiry_tamper():
    secret = b"s3cret"
    key = ("38.331", "101", "-")
    tok = dec.make_token(secret, key, "Monitor", "rrc_nr", days=30)
    info = dec.read_token(secret, tok)
    assert info["key"] == key and info["decision"] == "Monitor" and info["module"] == "rrc_nr"
    with pytest.raises(dec.DecisionError, match="expired"):
        dec.read_token(secret, tok, now=datetime.now().timestamp() + 31 * 86400)
    with pytest.raises(dec.DecisionError, match="wrong signature"):
        dec.read_token(b"other", tok)
    body, sig = tok.split(".")
    forged = dec._b64(dec._unb64(body).replace(b'"d":"MONITOR"', b'"d":"NA"')) + "." + sig
    with pytest.raises(dec.DecisionError):
        dec.read_token(secret, forged)


def test_secret_from_env_or_file(cfg, monkeypatch):
    s1 = dec.load_secret(cfg)
    assert s1 == dec.load_secret(cfg) and (cfg.db_path.parent / ".token_secret").exists()
    monkeypatch.setenv("CRW_TOKEN_SECRET", "from-env")
    assert dec.load_secret(cfg) == b"from-env"


def test_check_decision_values():
    assert dec.check("na", "") == ("Not applicable", "")
    assert dec.check("Monitor", "2027-01-15") == ("Monitor", "2027-01-15")
    with pytest.raises(dec.DecisionError):
        dec.check("Monitor", "next week")
    with pytest.raises(dec.DecisionError):
        dec.check("Maybe", "")


# ---- web: decision link, card, queue, outbox ----------------------------------------------------

@pytest.fixture
def client(cfg):
    from cr_watcher.web.app import create_app
    from conftest import FIXTURES
    app = create_app(cfg, None, offline_sources=[("week 1", FIXTURES)], allow_live=False)
    app.testing = True
    return app.test_client()


def csrf(page):
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


def test_decision_link_recorded_once(cfg, client):
    keys = setup_crs(cfg, ROWS)
    run_notify(cfg, keys)
    rrc = next(t for n, t in outbox_files(cfg).items() if "weekly-rrc_nr" in n)
    link = re.search(r'href="http://127.0.0.1:8765(/d/[^"]+)"[^>]*>Needs implementation', rrc).group(1)
    page = client.get(link, **HOST).get_data(as_text=True)
    assert "Decision: <strong>Needs implementation</strong>" in page and 'value="[RRC NR lead]"' in page
    with Store(cfg.db_path) as st:
        assert st.decisions_for("38.331", "101") == []              # opening the link records nothing
    form = {"csrf_token": csrf(page), "detail": "MP2.3", "comment": "small", "who": "Ravi"}
    r = client.post(link, data=form, **HOST, follow_redirects=True)
    assert "recorded “Needs implementation”" in r.get_data(as_text=True)
    assert client.post(link, data=form, **HOST).status_code == 409   # single use
    with Store(cfg.db_path) as st:
        ds = st.decisions_for("38.331", "101")
    assert len(ds) == 1 and (ds[0]["decision"], ds[0]["detail"], ds[0]["channel"], ds[0]["decided_by"]) == \
        ("Needs implementation", "MP2.3", "email", "Ravi")
    card = client.get("/cr/38.331/101", **HOST).get_data(as_text=True)
    assert "<strong>Needs implementation</strong> · MP2.3" in card and "via email" in card
    assert "weekly email to rrc-nr.lead@example.com (preview, not sent)" in card     # timeline


def test_bad_link_is_refused(cfg, client):
    assert client.get("/d/abc.def", **HOST).status_code == 400


def test_decide_on_card_and_reply_channel(cfg, client):
    setup_crs(cfg, ROWS)
    page = client.get("/cr/38.331/100", **HOST).get_data(as_text=True)
    url = "/cr/38.331/100/-/decide"
    client.post(url, data={"csrf_token": csrf(page), "decision": "Monitor", "detail": "soon", "who": "P"}, **HOST)
    with Store(cfg.db_path) as st:
        assert st.decisions_for("38.331", "100") == []              # bad date refused
    client.post(url, data={"csrf_token": csrf(page), "decision": "NA", "detail": "network only",
                           "who": "Owner", "channel": "reply"}, **HOST)
    with Store(cfg.db_path) as st:
        d = st.decisions_for("38.331", "100")[0]
    assert (d["decision"], d["channel"]) == ("Not applicable", "reply")


def test_new_revision_reopens_decided_cr(cfg, client):
    setup_crs(cfg, ROWS)
    with Store(cfg.db_path) as st:
        st.add_decision(("38.331", "101", "-"), "Already implemented", "CL 1234", "", "Ravi", "web")
    keys = setup_crs(cfg, [("38.331", "101", "1", "Big RRC change", "High")])     # rev 1 arrives
    with Store(cfg.db_path) as st:
        it = next(i for i in collect(st, rt.load_owners(cfg.owners_file)) if i.key[1] == "101")
    assert it.key[2] == "1" and it.state["status"] == "reopened" and it.to_decide
    run_notify(cfg, keys)
    rrc = next(t for n, t in outbox_files(cfg).items() if "weekly-rrc_nr" in n)
    assert "Reopened: rev - was decided &ldquo;Already implemented&rdquo; by Ravi" in rrc
    card = client.get("/cr/38.331/101", **HOST).get_data(as_text=True)
    assert "Reopened: rev - was decided “Already implemented”" in card


# ---- reminders ----------------------------------------------------------------------------------

def test_reminder_sent_exactly_once(cfg):
    keys = setup_crs(cfg, ROWS)
    run_notify(cfg, keys)                                           # week 1: emailed
    with Store(cfg.db_path) as st:
        st.add_decision(("38.331", "100", "-"), "Monitor", "", "", "Ravi", "web")   # one decided
    later = datetime.now(timezone.utc) + timedelta(days=8)
    s2 = run_notify(cfg, [], now=later)
    s3 = run_notify(cfg, [], now=later + timedelta(days=7))
    # rrc_nr (CR 101) and nas (CR 200); CR 102 is pre-filtered (AI: all layers Low/None), CR 100 decided
    assert (s2.reminders, s3.reminders) == (2, 0)                   # and never again
    with Store(cfg.db_path) as st:
        r = [dict(x) for x in st.db.execute("SELECT * FROM cr_mail WHERE kind='reminder' AND module='rrc_nr'")]
    assert len(r) == 1 and '"101"' in r[0]["keys"] and '"100"' not in r[0]["keys"]


def test_no_reminder_before_due(cfg):
    keys = setup_crs(cfg, ROWS)
    run_notify(cfg, keys)
    assert run_notify(cfg, [], now=datetime.now(timezone.utc) + timedelta(days=3)).reminders == 0


# ---- queue page ----------------------------------------------------------------------------------

def test_queue_page_counts_bulk_and_export(cfg, client):
    setup_crs(cfg, ROWS)
    page = client.get("/queue/rrc_nr", **HOST).get_data(as_text=True)
    assert "My queue – [RRC NR lead]" in page
    assert page.index("38.331 CR 101") < page.index("38.331 CR 100")     # High first
    assert "Confirm all 1 pre-filtered" in page
    assert "38.331 CR 103" not in page                                     # pre-filtered tab only
    assert "38.331 CR 103" in client.get("/queue/rrc_nr?tab=prefiltered", **HOST).get_data(as_text=True)
    assert "38.331 CR 100" not in client.get("/queue/rrc_nr?chip=High", **HOST).get_data(as_text=True)
    tok = csrf(page)
    client.post("/queue/rrc_nr/bulk", data={"csrf_token": tok, "action": "monitor", "who": "Ravi",
                                            "sel": ["38.331|100|-"]}, **HOST)
    client.post("/queue/rrc_nr/bulk", data={"csrf_token": tok, "action": "confirm_prefiltered", "who": "Ravi"}, **HOST)
    with Store(cfg.db_path) as st:
        assert st.decisions_for("38.331", "100")[0]["decision"] == "Monitor"
        d = st.decisions_for("38.331", "103")[0]
    assert (d["decision"], d["detail"]) == ("Not applicable", "feature Sidelink not in product")
    page = client.get("/queue/rrc_nr?tab=decided", **HOST).get_data(as_text=True)
    assert "Ravi" in page and "Decided · 2" in page
    client.post("/queue/rrc_nr/bulk", data={"csrf_token": tok, "action": "reassign", "owner": "l2", "who": "Ravi",
                                            "sel": ["38.331|101|-"]}, **HOST)
    assert "reassigned: 1 of 3" in client.get("/queue/rrc_nr", **HOST).get_data(as_text=True)
    x = client.get("/queue/l2/export.xlsx", **HOST)
    assert x.status_code == 200 and x.data[:2] == b"PK"            # an .xlsx is a zip
    from openpyxl import load_workbook
    import io
    ws = load_workbook(io.BytesIO(x.data)).active
    assert ws["A1"].value == "Impact" and ws["C2"].value == "101"


def test_dashboard_and_outbox(cfg, client):
    keys = setup_crs(cfg, ROWS)
    run_notify(cfg, keys)
    dash = client.get("/", **HOST).get_data(as_text=True)
    assert "Open items per team" in dash and "[NAS lead]" in dash
    ob = client.get("/outbox", **HOST).get_data(as_text=True)
    name = re.search(r'/outbox/run1/([^"]*weekly-nas[^"]*\.html)', ob).group(1)
    assert "NAS cause fix" in client.get(f"/outbox/run1/{name}", **HOST).get_data(as_text=True)
    assert client.get("/outbox/run1/..%2F..%2Fcr.db", **HOST).status_code == 404


def test_weekly_run_writes_previews(monkeypatch, cfg, capsys):
    from cr_watcher import main as cli
    from conftest import FIXTURES, WEEK2
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    cli.main(["--offline", str(FIXTURES), "backfill"])
    assert cli.main(["--offline", str(WEEK2), "run"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"Emails: \d+ weekly", out) and "preview files in" in out
    assert any((cfg.outbox_dir / "run2").glob("*weekly*.eml"))


def test_unrated_crs_get_decision_links_too(cfg):
    keys = setup_crs(cfg, [("24.501", "400", "-", "NAS fix without AI", None)])
    run_notify(cfg, keys)
    nas = next(t for n, t in outbox_files(cfg).items() if "weekly-nas" in n)
    assert "Not rated" in nas and nas.count("/d/") == 4
