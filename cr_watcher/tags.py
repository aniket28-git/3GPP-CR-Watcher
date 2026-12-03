"""Phase 6: tag every CR with generation, layer and features, and find bundles.

Rules only, no AI. Every rule can be overridden or extended in config.yaml under
`tag_rules:` (see DEFAULT_RULES below for the shape). Tags are stored in the
cr_tag table with source "rule", so later phases can add "ai" or "manual" tags
without the rules overwriting them.

Python idiom - re.compile(pattern) builds a regular-expression object once;
pattern.search(text) then returns a match or None (falsy), like regexec() in C.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from cr_watcher.parse import CrRecord

GENERATIONS = ["NR", "LTE", "multi-RAT", "3G", "2G", "6G"]   # display order
LAYERS = ["PHY", "MAC", "RLC", "PDCP", "RRC", "NAS", "Stage 2", "Other"]

# ---------------------------------------------------------------------------
# Default rules. config.yaml `tag_rules:` may replace any of the four keys.
# ---------------------------------------------------------------------------
DEFAULT_RULES: dict = {
    # Spec-number prefix -> generation(s). The LONGEST matching prefix wins,
    # so "24.008" beats "24.". 6G gets entries once 3GPP allocates spec numbers.
    "generation_map": {
        "38.": ["NR"],
        "36.": ["LTE"],
        "25.": ["3G"],
        "45.": ["2G"],
        "44.": ["2G"],
        "24.501": ["NR"],      # 5GS NAS
        "24.301": ["LTE"],     # EPS NAS (LTE, NB-IoT, LTE-M)
        "24.008": ["2G", "3G"],
    },
    # Regex on "work items + title", applied per base generation, adding "multi-RAT".
    "multi_rat": {
        "NR": r"E-UTRA|\bLTE\b|EN-DC|NE-DC|NGEN-DC|MR-DC|[Ii]nter-RAT|inter-system",
        "LTE": r"\bNR\b|NR_|ENDC|EN-DC|NE-DC|MR-DC|[Ii]nter-RAT|5GC|SRVCC",
    },
    # Spec-number regex -> layer, first match wins.
    "layer_rules": [
        [r"^3[68]\.2\d\d$", "PHY"],      # 38.211-215, 36.211-214
        [r"^45\.0\d\d$", "PHY"],
        [r"^3[68]\.321$", "MAC"],
        [r"^3[68]\.322$", "RLC"],
        [r"^3[68]\.323$", "PDCP"],
        [r"^3[68]\.33[01]$", "RRC"],
        [r"^3[68]\.30[46]$", "RRC"],     # idle mode (304) and UE capabilities (306)
        [r"^25\.331$", "RRC"],
        [r"^44\.018$", "RRC"],
        [r"^3[68]\.300$", "Stage 2"],
        [r"^24\.", "NAS"],
    ],
    # Feature name -> regex on "work items + title" (case-sensitive; list variants).
    "features": {
        "NTN": r"NTN|[Nn]on-[Tt]errestrial|[Ss]atellite|5GSAT",
        "IoT NTN": r"IoT[_ -]?NTN|NBIOT_eMTC_NTN|IOT NTN",
        "NB-IoT": r"NB-?IoT|NBIOT",
        "LTE-M": r"LTE-M\b|eMTC",
        "RedCap": r"RedCap|redcap|REDCAP|[Rr]educed [Cc]apability",
        "AI/ML": r"AIML|AI/ML|AI_ML",
        "XR": r"\bXR\b|_XR_",
        "LP-WUS": r"LP-?WUS|LPWUS",
        "Sidelink": r"[Ss]idelink|\bSL\b|_SL_|V2X",
        "Positioning": r"[Pp]ositioning|_pos\b|_POS",
        "Ambient IoT": r"Ambient[_ ]IoT|A-IoT",
        "SON/MDT": r"\bSON\b|_SON|MDT",
        "MIMO": r"MIMO",
        "Mobility": r"_Mob_|[Mm]obility",
    },
    # Work items that are catch-alls, never a feature bundle.
    "no_bundle_wi": r"^(TEI\d*|DUMMY|NR_newRAT-Core)$",
}


@dataclass(frozen=True)
class Tag:
    kind: str           # 'generation' | 'layer' | 'feature'
    value: str
    source: str = "rule"


class TagRules:
    """Compiled rules. Build once per run: TagRules(cfg.tag_rules)."""

    def __init__(self, overrides: dict | None = None):
        rules = {**DEFAULT_RULES, **(overrides or {})}   # config keys replace defaults
        # Sort prefixes longest first, so "24.008" is tried before "24.".
        self.gen_map = sorted(rules["generation_map"].items(), key=lambda kv: -len(kv[0]))
        self.multi_rat = {g: re.compile(p) for g, p in rules["multi_rat"].items()}
        self.layer_rules = [(re.compile(p), layer) for p, layer in rules["layer_rules"]]
        self.features = [(name, re.compile(p)) for name, p in rules["features"].items()]
        self.no_bundle = re.compile(rules["no_bundle_wi"])

    def generations(self, spec: str, text: str) -> list[str]:
        base: list[str] = []
        for prefix, gens in self.gen_map:
            if spec.startswith(prefix):
                base = list(gens)
                break
        out = list(base)
        for g in base:
            pattern = self.multi_rat.get(g)
            if pattern and pattern.search(text) and "multi-RAT" not in out:
                out.append("multi-RAT")
        return out

    def layers(self, spec: str) -> list[str]:
        for pattern, layer in self.layer_rules:
            if pattern.search(spec):
                return [layer]
        return ["Other"]

    def feature_tags(self, text: str) -> list[str]:
        return [name for name, pattern in self.features if pattern.search(text)]

    def tag(self, rec: CrRecord) -> list[Tag]:
        text = f"{rec.wi} {rec.title}"
        tags = [Tag("generation", g) for g in self.generations(rec.spec, text)]
        tags += [Tag("layer", layer) for layer in self.layers(rec.spec)]
        tags += [Tag("feature", f) for f in self.feature_tags(text)]
        return tags

    def bundle_key(self, rec: CrRecord) -> tuple[str, str] | None:
        """(work item, meeting) for grouping CRs of one feature across specs, or None.

        The first work-item code is used; the TSG meeting when known, else the WG meeting.
        """
        wi = rec.wi.split(",")[0].strip()
        meeting = rec.tsg_meeting or rec.wg_meeting
        if not wi or not meeting or self.no_bundle.search(wi):
            return None
        return (wi, meeting)


def bundles(records: Iterable[CrRecord], rules: TagRules, min_specs: int = 2) -> list[dict]:
    """Group records into bundles that span at least `min_specs` specs.

    Returns [{"wi", "meeting", "specs": {spec: count}, "records": [...]}, ...],
    largest bundle first.
    """
    groups: dict[tuple[str, str], list[CrRecord]] = {}
    for rec in records:
        key = rules.bundle_key(rec)
        if key:
            groups.setdefault(key, []).append(rec)   # setdefault = "insert empty list if missing"
    out = []
    for (wi, meeting), recs in groups.items():
        specs: dict[str, int] = {}
        for r in recs:
            specs[r.spec] = specs.get(r.spec, 0) + 1
        if len(specs) >= min_specs:
            out.append({"wi": wi, "meeting": meeting, "specs": specs,
                        "records": sorted(recs, key=lambda r: (r.spec, r.cr_no, r.rev_num))})
    return sorted(out, key=lambda b: -len(b["records"]))
