"""Pytest configuration and fixtures."""

import os
import shutil
import sys
import tempfile

import pytest

_isolated_auth_dir: str | None = None


@pytest.fixture(autouse=True)
def reset_state():
    """Reset all shared state between tests."""
    from texas_grocery_mcp.state import StateManager

    StateManager.reset_sync()
    yield
    StateManager.reset_sync()


def _isolate_from_real_auth_dir() -> None:
    """Point the MCP at an empty temp auth dir for this test run.

    Settings default to ~/.texas-grocery-mcp, so unit tests used to read the
    developer's real auth.json, tokens.json and hash_overrides.json: with real
    OAuth tokens present, client code took the bearer path and tests failed on
    unmocked requests to HEB's live API. Done in pytest_configure, before any
    test module imports texas_grocery_mcp: settings are lru_cached and
    PERSISTED_QUERIES loads hash overrides at import time.
    """
    global _isolated_auth_dir
    _isolated_auth_dir = tempfile.mkdtemp(prefix="tgmcp-test-auth-")
    os.environ["AUTH_STATE_PATH"] = os.path.join(_isolated_auth_dir, "auth.json")
    os.environ["HASH_OVERRIDES_PATH"] = os.path.join(_isolated_auth_dir, "hash_overrides.json")
    os.environ.pop("HEB_DEFAULT_STORE", None)
    config_module = sys.modules.get("texas_grocery_mcp.utils.config")
    if config_module is not None:  # imported early by a plugin: drop cached settings
        config_module.get_settings.cache_clear()


def pytest_configure(config):
    """Register custom markers; isolate unit runs from the real auth dir."""
    config.addinivalue_line(
        "markers",
        "integration: mark test as integration test (requires real API access)",
    )
    if not config.getoption("--run-integration", default=False):
        _isolate_from_real_auth_dir()


def pytest_unconfigure(config):
    if _isolated_auth_dir:
        shutil.rmtree(_isolated_auth_dir, ignore_errors=True)


def pytest_collection_modifyitems(config, items):
    """Skip integration tests unless --run-integration is passed."""
    if not config.getoption("--run-integration", default=False):
        skip_integration = pytest.mark.skip(
            reason="Integration tests skipped. Use --run-integration to run."
        )
        for item in items:
            if "integration" in item.keywords:
                item.add_marker(skip_integration)


def pytest_addoption(parser):
    """Add custom command line options."""
    parser.addoption(
        "--run-integration",
        action="store_true",
        default=False,
        help="Run integration tests (requires authenticated session)",
    )
