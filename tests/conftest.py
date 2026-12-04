"""Shared test setup.

The real .env is loaded by load_config() into os.environ and would leak into
later tests (for example ENABLE_GEMINI_API=true, or a real API key). Pin the AI
settings per test; tests that need Gemini on override these with monkeypatch.
load_dotenv(override=False) never overwrites a variable that is already set.
"""

import pytest


@pytest.fixture(autouse=True)
def _isolate_gemini_env(monkeypatch):
    monkeypatch.setenv("ENABLE_GEMINI_API", "false")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "gemini-3.6-flash,gemini-3.5-flash-lite")


@pytest.fixture(autouse=True)
def _reset_gemini_quota_state():
    """Used-up-quota markers are process-wide; never let one test leak into another."""
    import modules.gemini_client as gc

    gc._exhausted_until.clear()
    gc._cooling_until.clear()
    yield
    gc._exhausted_until.clear()
    gc._cooling_until.clear()
