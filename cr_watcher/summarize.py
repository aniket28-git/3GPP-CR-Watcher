"""Phase 8: AI summary and impact per UE layer for each new CR / revision.

    make_client(cfg)          -> LlmClient (Anthropic or any OpenAI-compatible endpoint)
    build_prompt(...)         -> (system, user) text; ONLY public data goes in: the cover
                                 sheet (Phase 7), spec, title, category, release, tags
                                 (Phase 6), plus config team_profile and impact_rubric
    validate(text)            -> AiResult or ValueError (strict JSON schema check)
    summarize(store, ...)     -> one cr_ai row per CR revision; cached by input hash

Every value produced here is labelled "AI · check the CR" wherever it is shown, and a
lead's override (cr_override table) always wins over it.

Python idiom - typing.Protocol: describes the methods an object must have (like a C++
abstract base class, but any class with matching methods fits, no inheritance needed).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional, Protocol

import requests

from cr_watcher.config import Config

log = logging.getLogger(__name__)

# Bump when the prompt or the schema changes: every CR is then summarised again.
PROMPT_VERSION = "p8.1"

UE_LAYERS = ["PHY", "MAC", "RLC", "PDCP", "RRC", "NAS"]
RATINGS = ["High", "Medium", "Low", "None"]
ACTIONS = ["Already implemented? check", "Needs implementation", "Not applicable", "Monitor"]
EFFORTS = ["S", "M", "L"]
CONFIDENCES = ["High", "Medium", "Low"]

OK = "ok"
UNAVAILABLE = "AI unavailable"

DEFAULT_TEAM_PROFILE = (
    "We develop the UE (device) side of a cellular modem protocol stack: NR and LTE, "
    "layers PHY, MAC, RLC, PDCP, RRC and NAS (5GMM/5GSM and EMM/ESM). "
    "Shipping: Rel-17 and Rel-18 NR, Rel-18 IoT NTN (NB-IoT/eMTC over satellite), "
    "Rel-19 NR NTN, RedCap. Network-side only changes do not need UE work."
)
DEFAULT_RUBRIC = {
    "High": "New or changed mandatory UE behaviour, a new or changed information element in RRC or NAS, "
            "a new capability, or a change to a procedure the product already ships",
    "Medium": "Clarification that can change UE behaviour in corner cases; optional feature the product may support",
    "Low": "Wording clarification with no behaviour change; network-side only",
    "None": "That layer is not touched",
}


# ---- clients --------------------------------------------------------------------------------

class LlmError(Exception):
    """The LLM could not be reached or answered with an error.

    account_level=True: the problem is the account, not this CR (no credit, bad key,
    access refused). Asking again for the next CR would fail the same way, so the run
    stops calling the LLM after the first such error.
    """

    def __init__(self, message: str, account_level: bool = False):
        super().__init__(message)
        self.account_level = account_level


def http_error(status: int, text: str) -> LlmError:
    """LlmError for a non-200 answer; flags account-wide problems."""
    low = text.lower()
    account = status in (401, 403) or "credit balance" in low or "billing" in low or "quota" in low
    return LlmError(f"HTTP {status}: {text[:300]}", account_level=account)


class LlmClient(Protocol):
    model: str

    def complete(self, system: str, messages: list[dict]) -> str:
        """Send a system prompt plus chat messages, return the assistant's text."""
        ...


class AnthropicClient:
    """Anthropic Messages API over plain HTTPS (no SDK needed)."""
    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, model: str, api_key: str, timeout_s: float = 60, max_tokens: int = 1500,
                 endpoint: Optional[str] = None, session: Optional[requests.Session] = None):
        self.model, self.api_key, self.timeout_s, self.max_tokens = model, api_key, timeout_s, max_tokens
        self.url = endpoint or self.URL
        self.session = session or requests.Session()

    def complete(self, system: str, messages: list[dict]) -> str:
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        # No temperature: not every Claude model accepts it; the JSON check catches drift.
        body = {"model": self.model, "max_tokens": self.max_tokens, "system": system, "messages": messages}
        try:
            r = self.session.post(self.url, headers=headers, json=body, timeout=self.timeout_s)
        except requests.RequestException as exc:
            raise LlmError(f"{type(exc).__name__}: {exc}") from exc
        if r.status_code != 200:
            raise http_error(r.status_code, r.text)
        data = r.json()
        # The answer is a list of content blocks; we only ask for text.
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


class OpenAICompatibleClient:
    """Any endpoint speaking the OpenAI chat-completions API (e.g. a company LLM gateway)."""

    def __init__(self, model: str, api_key: str, endpoint: str, timeout_s: float = 60,
                 max_tokens: int = 1500, session: Optional[requests.Session] = None):
        if not endpoint:
            raise LlmError("llm.endpoint must be set for provider openai_compatible "
                           "(e.g. https://gateway.company/v1/chat/completions)")
        self.model, self.api_key, self.url = model, api_key, endpoint
        self.timeout_s, self.max_tokens = timeout_s, max_tokens
        self.session = session or requests.Session()

    def complete(self, system: str, messages: list[dict]) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        body = {"model": self.model, "max_tokens": self.max_tokens, "temperature": 0,
                "messages": [{"role": "system", "content": system}] + messages}
        try:
            r = self.session.post(self.url, headers=headers, json=body, timeout=self.timeout_s)
        except requests.RequestException as exc:
            raise LlmError(f"{type(exc).__name__}: {exc}") from exc
        if r.status_code != 200:
            raise http_error(r.status_code, r.text)
        return r.json()["choices"][0]["message"]["content"] or ""


def make_client(cfg: Config) -> tuple[Optional[LlmClient], str]:
    """Build the configured client. Returns (client, "") or (None, reason it is off)."""
    llm = cfg.llm
    if not llm.get("enabled", True):
        return None, "AI summaries are switched off (llm.enabled: false)"
    key_env = llm.get("api_key_env") or "ANTHROPIC_API_KEY"
    key = os.environ.get(key_env, "").strip()
    if not key:
        return None, f"no API key: environment variable {key_env} is not set"
    provider = (llm.get("provider") or "anthropic").lower()
    common = dict(model=llm.get("model") or "claude-sonnet-5-5", api_key=key,
                  timeout_s=float(llm.get("timeout_s", 60)), max_tokens=int(llm.get("max_tokens", 1500)))
    session = None
    if cfg.proxy:  # the same corporate proxy as the portal downloads
        session = requests.Session()
        session.proxies = {"http": cfg.proxy, "https": cfg.proxy}
    if provider == "anthropic":
        return AnthropicClient(endpoint=llm.get("endpoint"), session=session, **common), ""
    if provider in ("openai", "openai_compatible"):
        endpoint = llm.get("endpoint") or ("https://api.openai.com/v1/chat/completions" if provider == "openai" else "")
        try:
            return OpenAICompatibleClient(endpoint=endpoint, session=session, **common), ""
        except LlmError as exc:
            return None, str(exc)
    return None, f"unknown llm.provider {provider!r} (use anthropic or openai_compatible)"


# ---- prompt ---------------------------------------------------------------------------------

SCHEMA_TEXT = """Reply with ONE JSON object and nothing else (no markdown, no code fence):
{
  "summary": "2-3 lines of plain English: what the CR changes and why",
  "impact": {
    "PHY":  {"rating": "High|Medium|Low|None", "reason": "one line"},
    "MAC":  {...}, "RLC": {...}, "PDCP": {...}, "RRC": {...}, "NAS": {...}
  },
  "suggested_action": "Already implemented? check" | "Needs implementation" | "Not applicable" | "Monitor",
  "effort": "S" | "M" | "L",
  "confidence": "High" | "Medium" | "Low"
}
All six layers must be present. Use "None" for a layer the CR does not touch."""


def build_prompt(cr: dict, cover: dict, tags: dict, cfg: Config) -> tuple[str, str]:
    """Return (system, user) prompt texts. Only public 3GPP data and the team profile."""
    rubric = cfg.impact_rubric or DEFAULT_RUBRIC
    rubric_text = "\n".join(f"- {k}: {v}" for k, v in rubric.items())
    system = (
        "You help a UE modem protocol-stack team triage 3GPP change requests (CRs). "
        "Judge impact on THIS team's UE implementation, layer by layer, using the rubric. "
        "Base every statement only on the CR data given; if it is not enough, say so and lower "
        "your confidence. Do not invent clause content.\n\n"
        f"Team profile:\n{cfg.team_profile or DEFAULT_TEAM_PROFILE}\n\n"
        f"Impact rubric (per layer):\n{rubric_text}\n\n"
        "Effort guess for the UE work: S = days, M = a few weeks, L = more.\n\n" + SCHEMA_TEXT
    )
    other = ", ".join(f"{o['kind']}: {o.get('refs') or 'yes'}"
                      for o in cover.get("other_specs", []) if o.get("affected")) or "none"
    parts = [
        f"Spec: TS {cr['spec']}   CR {cr['cr_no']} rev {cr['rev']}   Category {cr['category']}   {cr['release']}",
        f"Title: {cr['title']}",
        f"Work item: {cr.get('wi') or '-'}",
        f"Tags: generation {', '.join(tags.get('generation', [])) or '-'}; "
        f"layer {', '.join(tags.get('layer', [])) or '-'}; feature {', '.join(tags.get('feature', [])) or '-'}",
        "",
        f"Reason for change:\n{cover.get('reason') or '-'}",
        f"\nSummary of change:\n{cover.get('summary') or '-'}",
        f"\nConsequences if not approved:\n{cover.get('consequences') or '-'}",
        f"\nClauses affected: {cover.get('clauses') or '-'}",
        f"Other specs affected: {other}",
    ]
    if cover.get("impact_analysis"):
        parts.append(f"\nImpact analysis (from the CR author):\n{cover['impact_analysis']}")
    return system, "\n".join(parts)


def input_hash(system: str, user: str) -> str:
    """Fingerprint of everything sent: a changed cover sheet, profile or prompt -> new hash."""
    return hashlib.sha256(f"{PROMPT_VERSION}\n{system}\n{user}".encode("utf-8")).hexdigest()[:16]


# ---- validation -----------------------------------------------------------------------------

@dataclass
class LayerImpact:
    rating: str
    reason: str


@dataclass
class AiResult:
    summary: str
    impact: dict[str, LayerImpact] = field(default_factory=dict)
    action: str = ""
    effort: str = ""
    confidence: str = ""

    def impact_json(self) -> str:
        return json.dumps({k: asdict(v) for k, v in self.impact.items()}, ensure_ascii=False)


def _pick(value, allowed: list[str], what: str) -> str:
    """Case-insensitive match of value against allowed words; ValueError if none fits."""
    v = str(value or "").strip()
    for a in allowed:
        if v.lower() == a.lower():
            return a
    raise ValueError(f"{what} must be one of {allowed}, got {v!r}")


def validate(text: str) -> AiResult:
    """Parse and check the model's answer. Raises ValueError with a short reason."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)          # tolerate a code fence
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the answer")
    try:
        data = json.loads(t[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON: {exc.msg} at char {exc.pos}") from exc
    if not isinstance(data, dict):
        raise ValueError("top level is not an object")

    summary = str(data.get("summary") or "").strip()
    if not summary:
        raise ValueError("summary is empty")
    if len(summary) > 800:
        raise ValueError("summary longer than 800 characters")
    impact_in = data.get("impact")
    if not isinstance(impact_in, dict):
        raise ValueError("impact must be an object with one entry per layer")
    by_upper = {str(k).upper(): v for k, v in impact_in.items()}
    impact = {}
    for layer in UE_LAYERS:
        entry = by_upper.get(layer)
        if not isinstance(entry, dict):
            raise ValueError(f"impact.{layer} missing")
        impact[layer] = LayerImpact(rating=_pick(entry.get("rating"), RATINGS, f"impact.{layer}.rating"),
                                    reason=str(entry.get("reason") or "").strip()[:300])
    return AiResult(
        summary=summary, impact=impact,
        action=_pick(data.get("suggested_action"), ACTIONS, "suggested_action"),
        effort=_pick(data.get("effort"), EFFORTS, "effort"),
        confidence=_pick(data.get("confidence"), CONFIDENCES, "confidence"),
    )


def ask(client: LlmClient, system: str, user: str) -> AiResult:
    """One request; on an invalid answer, one retry that names the problem. Raises ValueError/LlmError."""
    messages = [{"role": "user", "content": user}]
    answer = client.complete(system, messages)
    try:
        return validate(answer)
    except ValueError as first:
        log.info("invalid AI answer (%s) - retrying once", first)
        messages += [{"role": "assistant", "content": answer},
                     {"role": "user", "content": f"That answer was not valid: {first}. "
                                                 "Reply again with the JSON object only, exactly as specified."}]
        return validate(client.complete(system, messages))


# ---- run-level step -------------------------------------------------------------------------

@dataclass
class AiStats:
    done: int = 0
    cached: int = 0
    no_cover: int = 0                                   # nothing sent: no readable cover sheet
    failed: list[str] = field(default_factory=list)
    off_reason: str = ""                                # why AI did not run at all

    @property
    def summary_line(self) -> str:
        if self.off_reason and not (self.done or self.failed):
            return f"AI summaries: off - {self.off_reason}"
        if self.off_reason:
            return (f"AI summaries: {self.done} new, {len(self.failed)} unavailable, then "
                    f"{self.off_reason[:200]}")
        return (f"AI summaries: {self.done} new, {self.cached} unchanged (cached), "
                f"{self.no_cover} without a cover sheet, {len(self.failed)} unavailable")


def summarize(store, cfg: Config, keys: list[tuple[str, str, str]], client: Optional[LlmClient],
              progress: Optional[Callable[[str, int, int], None]] = None, force: bool = False) -> AiStats:
    """Summarise each CR revision once. Never raises for one CR."""
    from cr_watcher.report import cover_view   # local import: report imports this module too
    stats = AiStats()
    if client is None:
        stats.off_reason = "no LLM client"
        return stats
    crs = store.crs_by_key(keys)
    covers = store.covers_by_key(keys)
    tags = store.tags_by_key(keys)
    existing = store.ai_by_key(keys)
    for i, key in enumerate(keys):
        cr, cov = crs.get(key), cover_view(covers.get(key))
        if cr is None:
            continue
        # Nothing is sent without a readable cover sheet with some content.
        if not cov or not cov["readable"] or not (cov["reason"] or cov["summary"]):
            stats.no_cover += 1
            continue
        system, user = build_prompt(dict(cr), cov, tags.get(key, {}), cfg)
        h = input_hash(system, user)
        old = existing.get(key)
        if not force and old and old["status"] == OK and old["input_hash"] == h:
            stats.cached += 1
            continue
        if progress:
            progress(f"AI summary {key[0]} CR {key[1]} rev {key[2]}", i, len(keys))
        label = f"{key[0]} CR {key[1]} rev {key[2]}"
        try:
            res = ask(client, system, user)
            store.save_ai(key, OK, res, model=client.model, prompt_version=PROMPT_VERSION, input_hash=h)
            stats.done += 1
        except (ValueError, LlmError) as exc:
            store.save_ai(key, UNAVAILABLE, None, model=client.model, prompt_version=PROMPT_VERSION,
                          input_hash=h, error=str(exc)[:500])
            stats.failed.append(f"{label}: {exc}")
            log.warning("%s: AI unavailable - %s", label, exc)
            if getattr(exc, "account_level", False):
                # Same answer for every other CR: stop here. The rest keep no AI row, so the
                # next run (or `summarize`) asks for them once the account is fixed.
                stats.off_reason = f"stopped after an account problem - {exc}"
                break
        except Exception as exc:  # noqa: BLE001 - one CR must never stop the run
            store.save_ai(key, UNAVAILABLE, None, model=client.model, prompt_version=PROMPT_VERSION,
                          input_hash=h, error=f"{type(exc).__name__}: {exc}"[:500])
            stats.failed.append(f"{label}: {type(exc).__name__}: {exc}")
            log.exception("%s: unexpected error", label)
    return stats


# ---- overrides: a lead's correction always wins ---------------------------------------------

OVERRIDABLE = [f"impact.{layer}" for layer in UE_LAYERS] + ["action", "effort"]
OVERRIDE_CHOICES = {**{f"impact.{layer}": RATINGS for layer in UE_LAYERS}, "action": ACTIONS, "effort": EFFORTS}


def effective(ai_row, overrides: list) -> Optional[dict]:
    """AI row + overrides -> what to show. The newest override per field wins.

    Returns a dict with summary, impact {layer: {rating, reason, overridden}}, action,
    effort, confidence, model, created_at, status, error and `overrides` (the history).
    """
    if ai_row is None and not overrides:
        return None
    a = dict(ai_row) if ai_row is not None else {"status": UNAVAILABLE, "summary": "", "impact_json": None,
                                                    "action": "", "effort": "", "confidence": ""}
    impact = json.loads(a.get("impact_json") or "{}")
    out = {
        "status": a.get("status"), "error": a.get("error"), "summary": a.get("summary") or "",
        "model": a.get("model"), "created_at": a.get("created_at"), "confidence": a.get("confidence") or "",
        "impact": {layer: {"rating": impact.get(layer, {}).get("rating", ""),
                           "reason": impact.get(layer, {}).get("reason", ""), "overridden": None}
                   for layer in UE_LAYERS},
        "action": {"value": a.get("action") or "", "overridden": None},
        "effort": {"value": a.get("effort") or "", "overridden": None},
        "overrides": [dict(o) for o in overrides],
    }
    for o in sorted(out["overrides"], key=lambda o: o["id"]):      # oldest first, newest wins
        if o["field"].startswith("impact."):
            layer = o["field"].split(".", 1)[1]
            if layer in out["impact"]:
                out["impact"][layer]["rating"] = o["new"]
                out["impact"][layer]["overridden"] = o
        elif o["field"] in ("action", "effort"):
            out[o["field"]] = {"value": o["new"], "overridden": o}
    out["hot_layers"] = [(layer, v["rating"]) for layer, v in out["impact"].items()
                         if v["rating"] in ("High", "Medium", "Low")]
    return out
