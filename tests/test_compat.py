"""Tests for the Upwork MCP server's spec deviations (src/agent/upwork/compat.py).

Each shim exists because a real server response failed SDK validation and took the
whole run down. If a test here starts failing because the coercion is no longer
needed, delete the shim — don't loosen the test.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

import agent.upwork.compat  # noqa: F401  — applies the patches on import
from mcp_types._types import ListToolsResult


def _payload(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "tools": [],
        "ttlMs": 0,
        "cacheScope": "private",
        "resultType": "complete",
    }
    return {**base, **over}


def test_empty_cache_scope_becomes_private():
    """Upwork sends `cacheScope: ""`; the spec allows only public|private.

    "private" is the SDK's own default and the conservative reading — it forbids a
    shared cache from serving one user's response to another.
    """
    result = ListToolsResult.model_validate(_payload(cacheScope=""))
    assert result.cache_scope == "private"


@pytest.mark.parametrize("scope", ["public", "private"])
def test_valid_cache_scope_is_untouched(scope):
    """A conforming server must behave exactly as it did before the shim."""
    assert ListToolsResult.model_validate(_payload(cacheScope=scope)).cache_scope == scope


def test_omitted_cache_scope_still_defaults():
    payload = _payload()
    del payload["cacheScope"]
    assert ListToolsResult.model_validate(payload).cache_scope == "private"


def test_garbage_cache_scope_is_still_rejected():
    """The shim coerces one known-bad value, not anything that shows up."""
    with pytest.raises(ValidationError):
        ListToolsResult.model_validate(_payload(cacheScope="shared"))
