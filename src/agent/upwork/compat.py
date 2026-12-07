"""Tolerate spec deviations in Upwork's MCP server.

Imported for its side effect by `mcp_client`, before any session is opened.

Each shim here works around a server-side bug we cannot fix and the SDK will not
accept. Keep them narrow: coerce exactly the malformed value observed on the wire
and leave every valid value alone, so a fix on Upwork's end is a no-op rather than
a silent behaviour change. Delete a shim once the server is correct.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

from pydantic import BeforeValidator

import mcp_types._types as _types

log = logging.getLogger(__name__)


def _coerce_cache_scope(value: object) -> object:
    """Map the empty string to the SDK's own default.

    The 2026-07-28 wire format requires `cacheScope` to be "public" or "private".
    Upwork sends `""`, which fails validation and takes down every `tools/list` —
    i.e. every run. "private" is both the SDK default and the conservative reading:
    it forbids a shared cache from serving one user's response to another.
    """
    return "private" if value == "" else value


_RelaxedCacheScope = Annotated[
    Literal["public", "private"], BeforeValidator(_coerce_cache_scope)
]


def _patch_cache_scope() -> int:
    """Rebuild every CacheableResult subclass with the tolerant annotation.

    The field is declared on the base but each subclass compiles its own core
    schema, so patching the base alone would leave `ListToolsResult` untouched.
    """
    patched = 0
    for obj in vars(_types).values():
        if (
            isinstance(obj, type)
            and issubclass(obj, _types.CacheableResult)
            and "cache_scope" in getattr(obj, "model_fields", {})
        ):
            obj.model_fields["cache_scope"].annotation = _RelaxedCacheScope
            obj.model_rebuild(force=True)
            patched += 1
    return patched


_PATCHED = _patch_cache_scope()
log.debug("relaxed cacheScope on %d MCP result models", _PATCHED)
