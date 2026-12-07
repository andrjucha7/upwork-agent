"""Shared test setup.

Tests must run without a database, without network, and without a real Anthropic API
key. `agent.config.load()` requires DATABASE_URL and ANTHROPIC_API_KEY to be set (see
agent/config.py::_require), so we stub them in before any test imports agent.config.
`load()` is `@cache`d, so tests that change os.environ or the yaml files it reads must
clear that cache themselves (use the `clear_config_cache` fixture below).
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test-dummy-key")


@pytest.fixture
def clear_config_cache():
    """Clear agent.config.load()'s cache before and after the test.

    Needed by any test that mutates os.environ or config yaml and expects load()
    to pick up the change.
    """
    from agent import config as config_module

    config_module.load.cache_clear()
    yield
    config_module.load.cache_clear()
