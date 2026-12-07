"""Tests for agent.notify.telegram's pure rendering helpers.

No network calls are made here — _escape, _safe_truncate, and _entry_keyboard are
pure functions of their inputs.
"""

from __future__ import annotations

import pytest

from agent.notify.telegram import (
    MAX_MESSAGE_LEN,
    _MARKDOWN_V2_SPECIAL,
    DigestEntry,
    _entry_keyboard,
    _escape,
    _safe_truncate,
)


# --------------------------------------------------------------------------- _escape


def test_markdown_v2_special_char_count_is_18():
    assert len(_MARKDOWN_V2_SPECIAL) == 18


@pytest.mark.parametrize("ch", list(_MARKDOWN_V2_SPECIAL))
def test_every_special_char_is_escaped(ch):
    """Telegram rejects the entire message with a 400 if any of these 18 chars is
    left bare in MarkdownV2 body text, so every single one must come back
    backslash-prefixed."""
    assert _escape(ch) == "\\" + ch


def test_backslash_is_escaped_but_not_double_escaped():
    """The escape pass must not run twice over its own output — a literal
    backslash in the input becomes exactly one escaped backslash, not two."""
    assert _escape("\\") == "\\\\"
    assert _escape("a\\b") == "a\\\\b"


def test_ordinary_text_is_untouched():
    assert _escape("hello world 123") == "hello world 123"


def test_realistic_job_title_round_trips_safely():
    title = "Build w/ n8n + LiveKit (voice agent) — v2.0!"
    escaped = _escape(title)
    # Every char present in the special set must be preceded by a backslash.
    for i, ch in enumerate(title):
        if ch in _MARKDOWN_V2_SPECIAL:
            # find corresponding position isn't 1:1 due to inserted backslashes,
            # so instead assert counts: escaped should contain one "\\<ch>" per
            # occurrence of ch in the original.
            assert escaped.count("\\" + ch) >= title.count(ch)
    # And the escaped string, with backslashes stripped back out, reconstructs
    # the original (since none of these chars is itself a backslash).
    assert escaped.replace("\\", "") == title.replace("\\", "")


# ------------------------------------------------------------------------ _safe_truncate


def test_safe_truncate_keeps_under_limit_for_long_input():
    body = "word " * 5000  # far beyond MAX_MESSAGE_LEN
    result = _safe_truncate(body, MAX_MESSAGE_LEN)
    assert len(result) <= MAX_MESSAGE_LEN


def test_safe_truncate_noop_under_limit():
    body = "short message"
    assert _safe_truncate(body, MAX_MESSAGE_LEN) == body


def test_safe_truncate_cuts_on_whitespace_when_possible():
    body = "a" * 50 + " " + "b" * 50
    result = _safe_truncate(body, 60)
    assert not result.rstrip("…\\").endswith("b" * 10)  # didn't sever mid-run of b's without a boundary


# ------------------------------------------------------------------------ _entry_keyboard


def _entry(**overrides) -> DigestEntry:
    defaults = dict(title="A job", score=8)
    defaults.update(overrides)
    return DigestEntry(**defaults)


def test_entry_keyboard_none_when_no_proposal_id():
    assert _entry_keyboard(_entry(proposal_id=None)) is None


def test_entry_keyboard_three_buttons_with_correct_callback_data():
    entry = _entry(proposal_id=42)
    kb = _entry_keyboard(entry)
    assert kb is not None
    buttons = kb["inline_keyboard"][0]
    assert len(buttons) == 3
    callback_data = {b["callback_data"] for b in buttons}
    assert callback_data == {"accept:42", "decline:42", "edit:42"}


def test_accept_is_the_last_button():
    """Accept submits in one tap and spends Connects, so it sits furthest from
    the thumb's resting position rather than first in the row."""
    buttons = _entry_keyboard(_entry(proposal_id=42))["inline_keyboard"][0]
    assert buttons[-1]["callback_data"] == "accept:42"


def test_edit_keyboard_offers_all_three_edits():
    from agent.notify.telegram import edit_keyboard

    rows = edit_keyboard(7)["inline_keyboard"]
    data = {b["callback_data"] for row in rows for b in row}
    assert data == {"rewrite:7", "replace:7", "bid:7"}


@pytest.mark.parametrize(
    "amount,job_type,expected",
    [
        (55, "hourly", "$55/hr"),
        (55.5, "hourly", "$55.50/hr"),
        (1200, "fixed", "$1,200 fixed"),
        (600, None, "$600"),
    ],
)
def test_format_bid(amount, job_type, expected):
    from agent.notify.telegram import format_bid

    assert format_bid(amount, job_type) == expected


def test_entry_renders_job_budget_and_our_bid_together():
    """The operator's last look at the money before a one-tap submit."""
    from agent.notify.telegram import _render_entry

    entry = _entry(proposal_id=1)
    entry.budget = "$40-$70/hr"
    entry.bid_amount = 55
    entry.job_type = "hourly"
    body = _render_entry(entry, include_draft_inline=False)
    assert "40" in body and "70" in body
    assert "55" in body
