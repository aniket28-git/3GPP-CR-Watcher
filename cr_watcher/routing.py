"""Phase 9: who owns each CR, who else to tell, and what can be pre-filtered.

Two hand-written files next to config.yaml (paths: config `owners_file`, `product_file`):

  owners.yaml   modules (lead, email, optional `about`), ordered routing rules, fallback
  product.yaml  generations and features the product has, plus pre-filter rules

route()      -> Route(owner, notify, rule_id, source)   source = rule | ai-suggested | fallback
prefilter()  -> (True, reason) | (False, "")

Rule order (plan): clause rules, then feature rules, then work-item rules, then spec
rules, then the fallback. Within one kind, the first matching rule in the file wins.
Only the winning rule's `notify` list is used, so routing stays predictable.

Rules decide; the LLM is asked for an owner only when no rule matches, and its answer
is stored as a suggestion (source "ai-suggested"). A lead's reassignment or "restore"
is an override (cr_override table) and always wins, also on later runs and revisions.

Python idiom - fnmatch: shell-style wildcards ("5.3.5*", "38.21?") on plain strings.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Optional

import yaml

log = logging.getLogger(__name__)

RULE_KINDS = ["clauses", "feature", "wi", "spec"]        # evaluation order
MATCH_KEYS = {"spec", "clauses", "feature", "wi"}
RULE_KEYS = MATCH_KEYS | {"owner", "notify", "comment"}
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
UE_LAYERS = ["PHY", "MAC", "RLC", "PDCP", "RRC", "NAS"]

SOURCE_RULE, SOURCE_AI, SOURCE_FALLBACK, SOURCE_LEAD = "rule", "ai-suggested", "fallback", "lead"


class RoutingError(Exception):
    """owners.yaml / product.yaml is missing or wrong. The message says where."""


# ---- loading and validation -------------------------------------------------------------------

@dataclass
class Rule:
    index: int                      # 1-based position in owners.yaml
    match: dict                     # subset of spec / clauses / feature / wi
    owner: str
    notify: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        # The most specific key decides when the rule is tried (clauses before spec).
        return next(k for k in RULE_KINDS if k in self.match)

    @property
    def rule_id(self) -> str:
        desc = ", ".join(f"{k}={v}" for k, v in self.match.items())
        return f"rule {self.index} ({desc})"


@dataclass
class Owners:
    modules: dict[str, dict]        # key -> {"lead", "email", "about"}
    rules: list[Rule]
    fallback: str
    digest: str = ""                # fingerprint of the file, to notice edits

    def lead(self, module: str) -> str:
        m = self.modules.get(module) or {}
        return m.get("lead") or module


@dataclass
class Product:
    generations: list[str]
    features: dict[str, str]        # feature -> "Rel-19" | "undecided" | "no"
    prefilter: list[dict]


def _read_yaml(path: Path, what: str) -> dict:
    if not path.exists():
        raise RoutingError(f"{what} not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise RoutingError(f"{path.name}: not valid YAML - {exc}") from exc
    if not isinstance(data, dict):
        raise RoutingError(f"{path.name}: top level must be a mapping")
    return data


def _as_list(v) -> list:
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def load_owners(path: Path) -> Owners:
    """Read and check owners.yaml. Raises RoutingError naming the bad entry."""
    raw = _read_yaml(path, "owners file")
    name = path.name
    modules_in = raw.get("modules")
    if not isinstance(modules_in, dict) or not modules_in:
        raise RoutingError(f"{name}: 'modules:' must list at least one module")
    modules: dict[str, dict] = {}
    for key, m in modules_in.items():
        if not isinstance(m, dict):
            raise RoutingError(f"{name}: module {key!r} must be a mapping with lead and email")
        email = str(m.get("email") or "").strip()
        if not EMAIL.match(email):
            raise RoutingError(f"{name}: module {key!r} has a bad email {email!r}")
        modules[str(key)] = {"lead": str(m.get("lead") or key), "email": email,
                             "about": str(m.get("about") or "")}

    def check_module(ref, where: str) -> str:
        if str(ref) not in modules:
            raise RoutingError(f"{name}: {where} uses unknown module {ref!r} "
                               f"(known: {', '.join(modules)})")
        return str(ref)

    rules: list[Rule] = []
    seen: dict[str, int] = {}
    for i, r in enumerate(raw.get("rules") or [], start=1):
        if not isinstance(r, dict):
            raise RoutingError(f"{name}: rule {i} must be a mapping")
        unknown = set(r) - RULE_KEYS
        if unknown:
            raise RoutingError(f"{name}: rule {i} has unknown key(s) {sorted(unknown)} "
                               f"(allowed: {sorted(RULE_KEYS)})")
        match = {k: str(r[k]) for k in ["spec", "clauses", "feature", "wi"] if r.get(k) not in (None, "")}
        if not match:
            raise RoutingError(f"{name}: rule {i} matches nothing (give spec, clauses, feature or wi)")
        if "clauses" in match and "spec" not in match:
            raise RoutingError(f"{name}: rule {i} has clauses but no spec (clause numbers differ per spec)")
        if "owner" not in r:
            raise RoutingError(f"{name}: rule {i} has no owner")
        sig = json.dumps(match, sort_keys=True)
        if sig in seen:
            raise RoutingError(f"{name}: rule {i} duplicates rule {seen[sig]} ({sig})")
        seen[sig] = i
        rules.append(Rule(index=i, match=match, owner=check_module(r["owner"], f"rule {i} owner"),
                          notify=[check_module(n, f"rule {i} notify") for n in _as_list(r.get("notify"))]))

    fb = raw.get("fallback")
    fb_owner = fb.get("owner") if isinstance(fb, dict) else fb
    if not fb_owner:
        raise RoutingError(f"{name}: 'fallback: {{owner: <module>}}' is required")
    fallback = check_module(fb_owner, "fallback")
    return Owners(modules=modules, rules=rules, fallback=fallback,
                  digest=hashlib.sha256(path.read_bytes()).hexdigest()[:12])


def load_product(path: Path) -> Product:
    raw = _read_yaml(path, "product file")
    name = path.name
    gens = [str(g) for g in _as_list(raw.get("generations"))]
    if not gens:
        raise RoutingError(f"{name}: 'generations:' must list at least one, e.g. [LTE, NR]")
    feats = raw.get("features") or {}
    if not isinstance(feats, dict):
        raise RoutingError(f"{name}: 'features:' must map feature -> release / undecided / no")
    allowed = {"category", "ai_all_layers", "generation", "feature", "reason"}
    pre = []
    for i, p in enumerate(_as_list(raw.get("prefilter")), start=1):
        if not isinstance(p, dict) or not p.get("reason"):
            raise RoutingError(f"{name}: prefilter {i} needs a condition and a reason")
        unknown = set(p) - allowed
        if unknown or len(set(p) - {"reason"}) != 1:
            raise RoutingError(f"{name}: prefilter {i} must have exactly one of "
                               f"category / ai_all_layers / generation / feature, plus reason")
        pre.append(dict(p))
    # str(False) would be "False": YAML reads `no` as a boolean, so normalise that to "no".
    features = {str(k): ("no" if v is False else str(v)) for k, v in feats.items()}
    return Product(generations=gens, features=features, prefilter=pre)


# ---- routing ------------------------------------------------------------------------------

@dataclass
class Route:
    owner: str
    notify: list[str]
    rule_id: str
    source: str                     # rule | ai-suggested | fallback | lead
    trace: list[str] = field(default_factory=list)   # what was checked, for the "test a CR" box


def split_clauses(text: str) -> list[str]:
    """'5.5.4.15a, 6.3.2 and 6.3.3; Annex G' -> ['5.5.4.15a', '6.3.2', '6.3.3', 'Annex G']"""
    parts = re.split(r"[,;\n]|\band\b", text or "")
    return [p.strip().rstrip(".") for p in parts if p.strip()]


def _rule_matches(rule: Rule, spec: str, clauses: list[str], features: list[str], wis: list[str]) -> bool:
    m = rule.match
    if "spec" in m and not fnmatchcase(spec, m["spec"]):
        return False
    if "clauses" in m and not any(fnmatchcase(c, m["clauses"]) for c in clauses):
        return False
    if "feature" in m and m["feature"].lower() not in (f.lower() for f in features):
        return False
    if "wi" in m and not any(fnmatchcase(w, m["wi"]) for w in wis):
        return False
    return True


def route(owners: Owners, cr: dict, tags: dict, cover: Optional[dict]) -> Optional[Route]:
    """Apply the rules. Returns None when only the fallback is left (caller may ask the AI)."""
    spec = cr["spec"]
    clauses = split_clauses((cover or {}).get("clauses") or "")
    features = tags.get("feature", [])
    wis = [w.strip() for w in (cr.get("wi") or "").split(",") if w.strip()]
    trace = []
    for kind in RULE_KINDS:
        for rule in (r for r in owners.rules if r.kind == kind):
            if _rule_matches(rule, spec, clauses, features, wis):
                trace.append(f"{rule.rule_id}: matches -> {rule.owner}")
                notify = [n for n in rule.notify if n != rule.owner]
                return Route(rule.owner, notify, rule.rule_id, SOURCE_RULE, trace)
            trace.append(f"{rule.rule_id}: no")
    return None


def fallback_route(owners: Owners, trace: Optional[list[str]] = None) -> Route:
    return Route(owners.fallback, [], "fallback", SOURCE_FALLBACK, (trace or []) + ["fallback"])


# ---- pre-filter ------------------------------------------------------------------------------

def prefilter(product: Product, cr: dict, tags: dict, ai_view: Optional[dict]) -> tuple[bool, str]:
    """(True, reason) if the CR cannot concern the product. Pre-filtered CRs stay listed."""
    gens = tags.get("generation", [])
    feats = tags.get("feature", [])
    for p in product.prefilter:
        if "category" in p and cr.get("category") in [str(c) for c in _as_list(p["category"])]:
            return True, str(p["reason"])
        if "generation" in p and gens and all(g in _as_list(p["generation"]) for g in gens if g != "multi-RAT"):
            return True, str(p["reason"])
        if "feature" in p and any(f in _as_list(p["feature"]) for f in feats):
            return True, str(p["reason"])
        if "ai_all_layers" in p and ai_view and ai_view.get("status") == "ok":
            allowed = str(p["ai_all_layers"]).split("|")
            ratings = [ai_view["impact"][layer]["rating"] for layer in UE_LAYERS]
            if all(r in allowed for r in ratings):
                return True, str(p["reason"])
    # Generation or feature the product does not have
    real = [g for g in gens if g != "multi-RAT"]
    if real and not any(g in product.generations for g in real):
        return True, f"generation {'/'.join(real)} not in product"
    for f in feats:
        if product.features.get(f, "").lower() in ("no", "false", "not supported"):
            return True, f"feature {f} not in product"
    return False, ""


# ---- AI suggestion when no rule matched -----------------------------------------------------

def suggest_owner(client, owners: Owners, cr: dict, cover: Optional[dict], ai_view: Optional[dict]) -> Optional[str]:
    """Ask the LLM which module should own the CR. Returns a module key or None."""
    mods = "\n".join(f"- {k}: {m['lead']}{' - ' + m['about'] if m['about'] else ''}"
                     for k, m in owners.modules.items())
    hot = ", ".join(f"{layer} {v['rating']}" for layer, v in (ai_view or {}).get("impact", {}).items()
                    if v.get("rating") in ("High", "Medium", "Low")) or "unknown"
    system = ("You route 3GPP change requests to the module team of a UE modem stack that should "
              "own them. Reply with ONE JSON object only: {\"owner\": \"<module key>\", \"reason\": \"one line\"}. "
              "The owner must be one of these module keys:\n" + mods)
    user = (f"TS {cr['spec']} CR {cr['cr_no']} rev {cr['rev']}: {cr['title']}\n"
            f"Work item: {cr.get('wi') or '-'}\nClauses affected: {(cover or {}).get('clauses') or '-'}\n"
            f"Summary of change: {((cover or {}).get('summary') or '-')[:1500]}\nAI layer impact: {hot}")
    try:
        text = client.complete(system, [{"role": "user", "content": user}])
        m = re.search(r"\{.*\}", text, re.S)
        owner = json.loads(m.group(0)).get("owner") if m else None
    except Exception as exc:  # noqa: BLE001 - a suggestion is optional; fall back quietly
        log.info("owner suggestion failed: %s", exc)
        return None
    return owner if owner in owners.modules else None


# ---- what to show: automatic route + a lead's overrides -------------------------------------

def effective_route(row, overrides: list, owners: Optional[Owners] = None) -> Optional[dict]:
    """cr_route row + overrides of this CR (any revision, newest wins) -> view dict.

    Overrides of earlier revisions carry forward: if a lead moved CR 5618 to the NTN team
    at rev 1, rev 2 lands there too.
    """
    if row is None:
        return None
    v = {"owner": row["owner"], "notify": json.loads(row["notify"] or "[]"), "rule_id": row["rule_id"],
         "source": row["source"], "prefiltered": bool(row["prefiltered"]), "reason": row["reason"] or "",
         "auto_owner": row["owner"], "reassigned": None, "restored": None, "updated_at": row["updated_at"]}
    for o in sorted((dict(o) for o in overrides), key=lambda o: o["id"]):
        if o["field"] == "owner":
            v["owner"], v["source"], v["reassigned"] = o["new"], SOURCE_LEAD, o
            v["rule_id"] = f"reassigned by {o['who']}"
        elif o["field"] == "prefilter":
            v["restored"] = o if o["new"] == "restored" else None
    if v["restored"]:
        v["prefiltered"] = False
    v["notify"] = [n for n in v["notify"] if n != v["owner"]]
    if owners:
        v["owner_lead"] = owners.lead(v["owner"])
        v["owner_email"] = (owners.modules.get(v["owner"]) or {}).get("email", "")
        v["notify_leads"] = [owners.lead(n) for n in v["notify"]]
    return v


@dataclass
class RouteStats:
    routed: int = 0
    by_source: dict = field(default_factory=dict)
    prefiltered: int = 0
    error: str = ""                 # owners/product file problem: routing skipped

    @property
    def summary_line(self) -> str:
        if self.error:
            return f"Routing: skipped - {self.error}"
        src = ", ".join(f"{n} {k}" for k, n in sorted(self.by_source.items()))
        return f"Routing: {self.routed} CRs ({src or 'none'}), {self.prefiltered} pre-filtered"


def route_all(store, cfg, keys: list[tuple[str, str, str]], client=None) -> RouteStats:
    """Route and pre-filter each key; store the automatic result in cr_route."""
    from cr_watcher.report import cover_view          # local imports avoid import cycles
    from cr_watcher.summarize import effective
    stats = RouteStats()
    try:
        owners, product = load_owners(cfg.owners_file), load_product(cfg.product_file)
    except RoutingError as exc:
        stats.error = str(exc)
        return stats
    crs, covers, tags = store.crs_by_key(keys), store.covers_by_key(keys), store.tags_by_key(keys)
    ai_rows, ai_over, old = store.ai_by_key(keys), store.overrides_by_key(keys), store.routes_by_key(keys)
    for key in keys:
        cr = crs.get(key)
        if cr is None:
            continue
        cr, cov, t = dict(cr), cover_view(covers.get(key)), tags.get(key, {})
        ai_view = effective(ai_rows.get(key), ai_over.get(key, []))
        r = route(owners, cr, t, cov)
        if r is None:
            prev = old.get(key)
            if prev and prev["source"] == SOURCE_AI and prev["owners_digest"] == owners.digest:
                # keep the earlier suggestion: same owners.yaml, no need to ask again
                r = Route(prev["owner"], json.loads(prev["notify"] or "[]"), prev["rule_id"], SOURCE_AI)
            else:
                suggestion = suggest_owner(client, owners, cr, cov, ai_view) if client else None
                r = (Route(suggestion, [], "AI suggestion (no rule matched)", SOURCE_AI) if suggestion
                     else fallback_route(owners))
        pre, why = prefilter(product, cr, t, ai_view)
        store.save_route(key, r.owner, r.notify, r.rule_id, r.source, pre, why, owners.digest)
        stats.routed += 1
        stats.by_source[r.source] = stats.by_source.get(r.source, 0) + 1
        stats.prefiltered += int(pre)
    return stats
