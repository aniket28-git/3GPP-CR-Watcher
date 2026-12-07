"""Phase 10: a lead's decision on a CR, and the signed links that record one from an email.

Four decisions (plan, Phase 10), each with one optional extra field:

    Already implemented   code reference (CL, commit or branch)
    Needs implementation  target SW release
    Not applicable        reason
    Monitor               revisit date (YYYY-MM-DD)

Decisions are stored per CR revision in cr_decision (newest row wins). A new revision of a
decided CR is "reopened": it shows in the queue again, with a note naming the old decision.

Decision links: the email carries /d/<token>, where token = payload + HMAC-SHA256 signature.
The secret comes from an environment variable (config mail.token_secret_env); if that is not
set, a random secret is created once in data/.token_secret (never committed). A token is
valid for mail.token_days (30) and can be used once (cr_token_used).

Python idiom - hmac.compare_digest: compares two signatures in constant time, so the time
taken does not leak how many leading characters matched (like a careful memcmp).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

DECISIONS = ["Already implemented", "Needs implementation", "Not applicable", "Monitor"]
DETAIL_LABEL = {
    "Already implemented": "Code reference (CL, commit or branch)",
    "Needs implementation": "Target SW release",
    "Not applicable": "Reason",
    "Monitor": "Revisit date (YYYY-MM-DD)",
}
SHORT = {"Already implemented": "ALREADY", "Needs implementation": "NEEDS", "Not applicable": "NA", "Monitor": "MONITOR"}
FROM_SHORT = {v: k for k, v in SHORT.items()}           # reply words -> decision
CHANNELS = ["web", "email", "reply"]
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DecisionError(ValueError):
    """Bad input for a decision (unknown decision, bad date ...)."""


def check(decision: str, detail: str) -> tuple[str, str]:
    """Normalise and validate a decision + detail. Accepts reply words too (NA, MONITOR ...)."""
    d = FROM_SHORT.get((decision or "").strip().upper(), (decision or "").strip())
    if d not in DECISIONS:
        raise DecisionError(f"unknown decision {decision!r} (use one of {', '.join(DECISIONS)})")
    detail = (detail or "").strip()[:200]
    if d == "Monitor" and detail:
        if not DATE.match(detail):
            raise DecisionError("revisit date must look like 2027-01-15")
        try:
            date.fromisoformat(detail)
        except ValueError as exc:
            raise DecisionError(f"not a real date: {detail}") from exc
    return d, detail


# ---- signed tokens ----------------------------------------------------------------------------

def load_secret(cfg) -> bytes:
    """The HMAC key: env variable first, else data/.token_secret (created once)."""
    env_name = (cfg.mail or {}).get("token_secret_env") or "CRW_TOKEN_SECRET"
    val = os.environ.get(env_name, "").strip()
    if val:
        return val.encode("utf-8")
    path = Path(cfg.db_path).parent / ".token_secret"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip().encode("utf-8")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(secret: bytes, key: tuple[str, str, str], decision: str, module: str,
               days: int = 30, now: Optional[float] = None) -> str:
    """URL-safe token: base64(json payload) + '.' + base64(HMAC of that payload)."""
    exp = int((now or time.time()) + days * 86400)
    payload = json.dumps({"s": key[0], "c": key[1], "r": key[2], "d": SHORT[decision], "m": module, "e": exp,
                          "n": secrets.token_hex(4)}, separators=(",", ":")).encode("utf-8")
    body = _b64(payload)
    sig = _b64(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_token(secret: bytes, token: str, now: Optional[float] = None) -> dict:
    """Verify a token. Returns {key, decision, module, expires}; raises DecisionError if bad."""
    try:
        body, sig = token.split(".")
        good = _b64(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    except (ValueError, UnicodeEncodeError) as exc:
        raise DecisionError("this decision link is damaged") from exc
    if not hmac.compare_digest(sig, good):
        raise DecisionError("this decision link is not valid (wrong signature)")
    p = json.loads(_unb64(body))
    if (now or time.time()) > p["e"]:
        raise DecisionError("this decision link has expired (links are valid for 30 days); "
                            "decide on the CR page instead")
    return {"key": (p["s"], p["c"], p["r"]), "decision": FROM_SHORT[p["d"]], "module": p["m"],
            "expires": datetime.fromtimestamp(p["e"], timezone.utc)}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---- queue state -----------------------------------------------------------------------------

def rev_order(rev: str) -> int:
    """'-' < '1' < '2' ... (the first revision of a CR is written '-')."""
    return -1 if rev in ("-", "") else int(rev) if str(rev).isdigit() else 99


def revisit_date(decision_row) -> Optional[date]:
    """The revisit date of a "Monitor" decision, or None (no date, or another decision)."""
    if decision_row is None or decision_row["decision"] != "Monitor":
        return None
    try:
        return date.fromisoformat((decision_row["detail"] or "").strip())
    except ValueError:
        return None


def state(rev: str, decisions: list, today: Optional[date] = None) -> dict:
    """Decision state of one CR revision, given ALL decisions of the CR (rows, oldest first).

    returns {"status": "decided" | "revisit" | "reopened" | "open", "decision": row or None,
             "previous": row or None}
    Phase 12.7: "revisit" = the newest decision is Monitor and its revisit date has come
    (today or earlier). The CR is back in the lead's queue to decide again; the Monitor
    decision is still returned so pages can say "monitored since ...".
    """
    mine = [d for d in decisions if d["rev"] == rev]
    if mine:
        due = revisit_date(mine[-1])
        if due is not None and due <= (today or date.today()):
            return {"status": "revisit", "decision": mine[-1], "previous": None}
        return {"status": "decided", "decision": mine[-1], "previous": None}
    older = [d for d in decisions if rev_order(d["rev"]) < rev_order(rev)]
    if older:
        return {"status": "reopened", "decision": None, "previous": older[-1]}
    return {"status": "open", "decision": None, "previous": None}


def is_recent(iso: str, days: int = 7) -> bool:
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(iso) <= timedelta(days=days)
    except (TypeError, ValueError):
        return False
