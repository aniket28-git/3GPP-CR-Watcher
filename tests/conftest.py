"""Shared pytest fixtures.

pytest finds every function named test_* in files named test_*.py. A function
decorated with @pytest.fixture is injected into any test that names it as a
parameter - pytest's form of dependency injection.
"""

from pathlib import Path

import pytest

from cr_watcher.config import Config

FIXTURES = Path(__file__).parent / "fixtures"
WEEK2 = FIXTURES / "week2"
SPECS = ["24.501", "24.301", "38.331", "36.331", "38.321", "38.322", "38.323", "38.300", "36.300"]


def fixture_path(spec: str, folder: Path = FIXTURES) -> Path:
    return folder / f"portal_{spec.replace('.', '')}_rel18plus_p0.html"


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """autouse = applied to every test. Tests must never call a real LLM with your key,
    so the usual key variables are removed for the duration of each test."""
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def cfg(tmp_path) -> Config:
    """A Config whose DB, cache and reports live in a per-test temp folder."""
    return Config(
        specs=list(SPECS),
        output_dir=tmp_path / "reports",
        db_path=tmp_path / "cr.db",
        cache_dir=tmp_path / "cache",
        request_delay_s=0,
        owners_file=FIXTURES / "routing" / "owners.yaml",    # Phase 9: fixed test copies
        product_file=FIXTURES / "routing" / "product.yaml",
    )
