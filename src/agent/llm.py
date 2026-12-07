"""Shared Anthropic client concerns: pricing, token accounting, prompt caching.

Kept out of scoring.py and proposals.py because both need the same three things and
neither should own them.

Model constraints that are easy to get wrong and expensive to discover in production
(see AGENTS.md, "Model usage"):

- Haiku 4.5 is a pre-4.6 model. `output_config.effort` errors on it, and thinking
  requires an explicit `budget_tokens`. Scoring needs neither, so both are omitted.
- Haiku 4.5's minimum cacheable prefix is 4096 tokens. Below that, `cache_control` is
  accepted and silently does nothing. `maybe_cache` measures before marking.
- Opus 5 rejects `temperature` and `top_p`. Neither is ever passed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from anthropic import AsyncAnthropic

from .config import load

log = logging.getLogger(__name__)

# USD per million tokens, (input, output). Used only for the cost figure in the
# digest and the `runs` table — not for billing, so drift here is cosmetic.
_PRICING: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (3.0, 15.0),
}

# Anthropic's documented minimum cacheable prefix for Haiku 4.5. Sonnet and Opus
# sit at 1024, but the lower bound is what matters: marking a too-short prefix is
# a silent no-op, not an error.
_MIN_CACHEABLE_TOKENS = 4096


@cache
def client() -> AsyncAnthropic:
    env = load().env
    # The SDK sends `anthropic-workspace-id` on its own only for `ant auth login`
    # profiles, never for a key read from the environment. An identity-linked key
    # without it fails every request with a 400, so pass it explicitly when set.
    headers = (
        {"anthropic-workspace-id": env.anthropic_workspace_id}
        if env.anthropic_workspace_id
        else None
    )
    return AsyncAnthropic(api_key=env.anthropic_api_key, default_headers=headers)


@dataclass
class Usage:
    """Running token and cost total for one run."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    by_model: dict[str, int] = field(default_factory=dict)

    def add(self, model: str, usage: Any) -> tuple[int, int]:
        """Fold one response's usage in. Returns this call's (input, output)."""
        raw_in = getattr(usage, "input_tokens", 0) or 0
        raw_out = getattr(usage, "output_tokens", 0) or 0
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0

        self.input_tokens += raw_in
        self.output_tokens += raw_out
        self.cache_read_tokens += cache_read
        self.by_model[model] = self.by_model.get(model, 0) + 1

        price_in, price_out = _PRICING.get(model, (0.0, 0.0))
        # Cache reads bill at 0.1x, cache writes at 1.25x. Approximate — this figure
        # is for the operator's awareness, not accounting.
        self.cost_usd += (
            raw_in * price_in
            + cache_read * price_in * 0.1
            + cache_write * price_in * 1.25
            + raw_out * price_out
        ) / 1_000_000
        return raw_in, raw_out


async def maybe_cache(model: str, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark the last block cacheable, but only if the prefix clears the threshold.

    The scoring system prompt (skills + rubric) is identical across every batch in a
    run, so caching it is worth real money at 30 jobs a day. But a prefix under the
    model's minimum is accepted and ignored, which looks like caching working while
    the bill says otherwise. So: measure first.
    """
    if not blocks:
        return blocks
    try:
        counted = await client().messages.count_tokens(
            model=model,
            messages=[{"role": "user", "content": "."}],
            system=blocks,  # type: ignore[arg-type]
        )
        total = counted.input_tokens
    except Exception as exc:  # counting must never break a run
        log.debug("count_tokens failed (%s); skipping cache_control", exc)
        return blocks

    if total < _MIN_CACHEABLE_TOKENS:
        log.debug(
            "system prompt is %d tokens, below the %d minimum for %s; not caching",
            total,
            _MIN_CACHEABLE_TOKENS,
            model,
        )
        return blocks

    marked = [dict(b) for b in blocks]
    marked[-1]["cache_control"] = {"type": "ephemeral"}
    log.debug("caching %d-token system prefix for %s", total, model)
    return marked
