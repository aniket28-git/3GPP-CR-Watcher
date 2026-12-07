"""Load config.yaml into a typed Config object.

Python idiom - @dataclass: generates __init__, __repr__ and __eq__ from the
annotated fields, much like a C struct with a constructor for free.
"""

from __future__ import annotations  # lets us write `list[str]` style hints everywhere

from dataclasses import dataclass, field
from pathlib import Path

import yaml

# Project root = the folder that contains the cr_watcher package.
# Path(__file__) is this file; .resolve().parent goes up one directory.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config.yaml"


@dataclass
class Config:
    specs: list[str]
    min_release: int = 18
    max_release: int = 21
    categories_first: list[str] = field(default_factory=lambda: ["F", "B", "C"])
    proxy: str | None = None
    output_dir: Path = Path("reports")
    request_delay_s: float = 2.0
    db_path: Path = Path("data/cr.db")
    cache_dir: Path = Path("data/cache")
    cache_ttl_hours: float = 12.0
    timeout_s: float = 90.0
    max_pages_per_spec: int = 80
    # Phase 6: overrides for cr_watcher.tags.DEFAULT_RULES (generation_map, multi_rat,
    # layer_rules, features, no_bundle_wi). Empty = use the defaults.
    tag_rules: dict = field(default_factory=dict)
    # Phase 7: read the cover sheet of every new/revised CR (one TDoc download each).
    enrich_covers: bool = True
    # LibreOffice for legacy .doc cover sheets; None = look on PATH and in Program Files.
    soffice_path: str | None = None
    # Phase 8: LLM settings (provider, model, api_key_env, endpoint, timeout_s, max_tokens,
    # enabled), the team profile put into every prompt, and the impact rubric.
    llm: dict = field(default_factory=dict)
    team_profile: str = ""
    impact_rubric: dict = field(default_factory=dict)
    # Phase 9: routing files (relative paths are next to config.yaml)
    owners_file: Path = Path("owners.yaml")
    product_file: Path = Path("product.yaml")
    # Phase 10: lead emails (mode preview|smtp, SMTP settings, links or reply mode, reminders)
    mail: dict = field(default_factory=dict)
    # Phase 12: read chair notes / meeting reports for new CRs (one meeting folder per WG meeting)
    discussions: bool = True
    # Phase 12.9: your SW releases and their due dates, for the Releases page, e.g.
    # {"R25.1": "2027-03-31"}. Optional: without a date a release is listed but never "overdue".
    sw_releases: dict = field(default_factory=dict)

    def mail_opt(self, key: str, default=None):
        """One mail: setting with its default (keeps the defaults in one place)."""
        defaults = {"mode": "preview", "host": "", "port": 587, "starttls": True, "username_env": "",
                    "password_env": "", "from": "CR Watcher <cr-watcher@example.com>",
                    "base_url": "http://127.0.0.1:8765", "decision_mode": "links",
                    "token_secret_env": "CRW_TOKEN_SECRET", "token_days": 30, "reminder_days": 7,
                    "owner_email": "", "outbox_dir": "reports/outbox"}
        v = self.mail.get(key)
        return v if v not in (None, "") else defaults.get(key, default)

    @property
    def outbox_dir(self) -> Path:
        p = Path(self.mail_opt("outbox_dir"))
        return p if p.is_absolute() else (self.output_dir.parent / p if self.output_dir else p)

    @property
    def release_ids(self) -> list[int]:
        """Portal release IDs for the configured range.

        The 3GPP portal numbers releases internally as Rel-N -> 175 + N
        (Rel-18 = 193, Rel-19 = 194, Rel-20 = 195), verified against the
        portal's release filter in M1.
        """
        return [175 + n for n in range(self.min_release, self.max_release + 1)]


def load_config(path: str | Path | None = None) -> Config:
    """Read YAML and turn relative paths into absolute ones next to the file."""
    cfg_path = Path(path) if path else DEFAULT_CONFIG
    cfg_path = cfg_path.resolve()
    # `with open(...) as f:` closes the file automatically, even on exceptions
    # (like a C++ RAII object going out of scope).
    with open(cfg_path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    base = cfg_path.parent

    def rel(p: str | None, default: str) -> Path:
        # Inner helper function: resolve a config path relative to the YAML file.
        return (base / (p or default)).resolve()

    return Config(
        specs=[str(s) for s in raw.get("specs", [])],
        min_release=int(raw.get("min_release", 18)),
        max_release=int(raw.get("max_release", 21)),
        categories_first=[str(c) for c in raw.get("categories_first", ["F", "B", "C"])],
        proxy=raw.get("proxy") or None,
        output_dir=rel(raw.get("output_dir"), "reports"),
        request_delay_s=float(raw.get("request_delay_s", 2)),
        db_path=rel(raw.get("db_path"), "data/cr.db"),
        cache_dir=rel(raw.get("cache_dir"), "data/cache"),
        cache_ttl_hours=float(raw.get("cache_ttl_hours", 12)),
        timeout_s=float(raw.get("timeout_s", 90)),
        max_pages_per_spec=int(raw.get("max_pages_per_spec", 80)),
        tag_rules=dict(raw.get("tag_rules") or {}),
        enrich_covers=bool(raw.get("enrich_covers", True)),
        soffice_path=raw.get("soffice_path") or None,
        llm=dict(raw.get("llm") or {}),
        team_profile=str(raw.get("team_profile") or "").strip(),
        impact_rubric=dict(raw.get("impact_rubric") or {}),
        owners_file=rel(raw.get("owners_file"), "owners.yaml"),
        product_file=rel(raw.get("product_file"), "product.yaml"),
        mail=dict(raw.get("mail") or {}),
        discussions=bool(raw.get("discussions", True)),
        # YAML turns 2027-03-31 into a date object; keep everything as text "YYYY-MM-DD"
        sw_releases={str(k): (str(v) if v is not None else "") for k, v in (raw.get("sw_releases") or {}).items()},
    )
