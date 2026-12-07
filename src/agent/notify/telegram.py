"""Telegram digest notifications.

Sends the morning digest (and error alerts) via the Telegram Bot API directly
over httpx — no telegram library, per AGENTS.md. A missing bot token or chat id
must never fail the nightly run, so both public functions degrade to a logged
warning and `False` instead of raising.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
from pydantic import BaseModel

from agent.config import load

log = logging.getLogger(__name__)

# --------------------------------------------------------------------- config

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LEN = 4096
MAX_RETRIES = 3

# MarkdownV2 requires escaping every one of these outside of code blocks, or
# Telegram rejects the whole message with a 400. Order matters: backslash
# itself must be escaped first, or we'd double-escape the backslashes we add
# below for the other characters.
_MARKDOWN_V2_SPECIAL = "_*[]()~`>#+-=|{}.!"


def _escape(text: str) -> str:
    """Escape all MarkdownV2 special characters in `text`.

    Every piece of interpolated dynamic content (titles, reasoning, proposal
    text, budgets) must be passed through this before going into a message —
    Upwork job titles/descriptions routinely contain `.`, `-`, `!`, `(`, which
    MarkdownV2 treats as formatting syntax if left bare.
    """
    out = []
    for ch in text:
        if ch == "\\" or ch in _MARKDOWN_V2_SPECIAL:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


# ------------------------------------------------------------------- models


class DigestEntry(BaseModel):
    title: str
    url: str | None = None
    score: int
    reasoning: str | None = None
    budget: str | None = None
    client_country: str | None = None
    proposal_text: str | None = None
    connects_estimated: int | None = None
    # What we would bid, and which kind of number it is. Rendered directly under the
    # job's own budget so the two are compared at a glance before Accept is tapped —
    # one tap submits, so this line is the operator's last look at the money.
    bid_amount: float | None = None
    job_type: str | None = None
    # Set once the draft is persisted. None in dry-run, which is why the buttons
    # are attached per-entry rather than unconditionally.
    proposal_id: int | None = None


# --------------------------------------------------------------- rendering


def _safe_truncate(body: str, limit: int) -> str:
    """Truncate `body` to fit under `limit` chars, appending an escaped ellipsis.

    Cuts on a whitespace boundary where possible so we don't sever a
    backslash-escape pair (e.g. leaving a dangling `\\` at the end).
    """
    marker = _escape("…")
    if len(body) <= limit:
        return body
    budget = limit - len(marker)
    if budget < 0:
        return marker[:limit]
    cut = body[:budget]
    # Back off to the last whitespace so we don't split an escape pair like
    # "\\." in half.
    last_space = cut.rfind(" ")
    if last_space > 0:
        cut = cut[:last_space]
    return cut + marker


def _render_header(stats: dict[str, Any], shown: int, total: int) -> str:
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines = [f"*Upwork Digest — {_escape(date_str)}*", ""]

    def stat(label: str, key: str) -> str | None:
        val = stats.get(key)
        if val is None:
            return None
        return f"{_escape(label)}: {_escape(str(val))}"

    for label, key in (
        ("Jobs found", "jobs_found"),
        ("New", "jobs_new"),
        ("Excluded", "jobs_excluded"),
        ("Scored", "jobs_scored"),
        ("Proposals drafted", "proposals_generated"),
    ):
        line = stat(label, key)
        if line:
            lines.append(line)

    connects = stats.get("connects_estimated_total") or stats.get("connects_estimated")
    if connects is not None:
        lines.append(f"{_escape('Est. connects cost')}: {_escape(str(connects))}")

    lines.append("")
    lines.append(f"{_escape('Showing')} {shown}/{total}")
    dropped = total - shown
    if dropped > 0:
        lines.append(_escape(f"{dropped} more not shown"))

    body = "\n".join(lines)
    return _safe_truncate(body, MAX_MESSAGE_LEN)


def format_bid(amount: float, job_type: str | None) -> str:
    """"$55/hr" or "$1,200 fixed". Shared so the digest and the bot agree."""
    whole = f"${amount:,.0f}" if float(amount).is_integer() else f"${amount:,.2f}"
    if job_type == "hourly":
        return f"{whole}/hr"
    if job_type == "fixed":
        return f"{whole} fixed"
    return whole


def _render_entry(entry: DigestEntry, include_draft_inline: bool) -> str:
    lines = [f"*{_escape(entry.title)}*", f"{_escape('Score')}: {_escape(str(entry.score))}"]

    if entry.budget:
        lines.append(f"{_escape('Budget')}: {_escape(entry.budget)}")
    if entry.bid_amount is not None:
        lines.append(f"{_escape('Your bid')}: {_escape(format_bid(entry.bid_amount, entry.job_type))}")
    if entry.client_country:
        lines.append(f"{_escape('Client')}: {_escape(entry.client_country)}")
    if entry.connects_estimated is not None:
        lines.append(f"{_escape('Connects')}: {_escape(str(entry.connects_estimated))}")
    if entry.url:
        # Raw URLs are not escaped as MarkdownV2 body text — they're wrapped
        # in a link entity, and the escaping rules inside `[text](url)` differ
        # (only `)` and `\` need escaping in the URL part). Keep it simple and
        # safe by putting the escaped URL as plain link text via an inline link.
        safe_url = entry.url.replace("\\", "\\\\").replace(")", "\\)")
        lines.append(f"[{_escape('Open on Upwork')}]({safe_url})")
    if entry.reasoning:
        lines.append("")
        lines.append(_escape(entry.reasoning))
    if include_draft_inline and entry.proposal_text:
        lines.append("")
        lines.append(f"*{_escape('Draft proposal')}*")
        lines.append(_escape(entry.proposal_text))

    body = "\n".join(lines)
    return _safe_truncate(body, MAX_MESSAGE_LEN)


# ------------------------------------------------------------------- sending


async def _send_message(
    client: httpx.AsyncClient,
    token: str,
    chat_id: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    """Send a single MarkdownV2 message, retrying on 429 and 5xx."""
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "MarkdownV2",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    backoff = 1.0
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = await client.post(url, json=payload, timeout=30.0)
        except httpx.HTTPError as exc:
            log.warning("telegram: request failed on attempt %d: %s", attempt, exc)
            if attempt == MAX_RETRIES:
                return False
            await asyncio.sleep(backoff)
            backoff *= 2
            continue

        if resp.status_code == 200:
            return True

        if resp.status_code == 429:
            try:
                retry_after = resp.json().get("parameters", {}).get("retry_after", 1)
            except Exception:
                retry_after = 1
            log.warning("telegram: rate limited, sleeping %s seconds", retry_after)
            if attempt == MAX_RETRIES:
                return False
            await asyncio.sleep(float(retry_after))
            continue

        if 500 <= resp.status_code < 600:
            log.warning(
                "telegram: server error %d on attempt %d: %s",
                resp.status_code,
                attempt,
                resp.text,
            )
            if attempt == MAX_RETRIES:
                return False
            await asyncio.sleep(backoff)
            backoff *= 2
            continue

        # Other 4xx errors are not retryable — bad request, bad token, etc.
        try:
            description = resp.json().get("description", resp.text)
        except Exception:
            description = resp.text
        log.warning("telegram: request rejected (%d): %s", resp.status_code, description)
        return False

    return False


async def _send_all(
    token: str,
    chat_id: str,
    messages: list[tuple[str, dict[str, Any] | None]],
) -> bool:
    ok = True
    async with httpx.AsyncClient() as client:
        for msg, markup in messages:
            sent = await _send_message(client, token, chat_id, msg, markup)
            ok = ok and sent
    return ok


def _entry_keyboard(entry: DigestEntry) -> dict[str, Any] | None:
    """Buttons for acting on a draft from the phone.

    The operator submits on Upwork by hand, so these record what they did rather
    than doing anything on Upwork's side. Without them the `proposals` table would
    never leave 'draft' and the agent would keep re-surfacing jobs already applied to.
    """
    if entry.proposal_id is None:
        return None
    pid = entry.proposal_id
    return proposal_keyboard(pid)


def proposal_keyboard(proposal_id: int) -> dict[str, Any]:
    """The three buttons under every draft.

    Accept submits to Upwork in one tap and spends Connects, by the operator's
    explicit choice — there is no second confirmation. It is placed last so it is
    the hardest of the three to hit by accident.
    """
    return {
        "inline_keyboard": [
            [
                {"text": "Decline", "callback_data": f"decline:{proposal_id}"},
                {"text": "Edit", "callback_data": f"edit:{proposal_id}"},
                {"text": "Accept & send", "callback_data": f"accept:{proposal_id}"},
            ]
        ]
    }


def edit_keyboard(proposal_id: int) -> dict[str, Any]:
    """What Edit opens: the three things the operator may want to change."""
    return {
        "inline_keyboard": [
            [
                {"text": "Rewrite with feedback", "callback_data": f"rewrite:{proposal_id}"},
            ],
            [
                {"text": "Replace text", "callback_data": f"replace:{proposal_id}"},
                {"text": "Change bid", "callback_data": f"bid:{proposal_id}"},
            ],
        ]
    }


def _resolve_credentials() -> tuple[str, str] | None:
    cfg = load()
    token = cfg.env.telegram_bot_token
    chat_id = cfg.env.telegram_chat_id
    if not token or not chat_id:
        log.warning(
            "telegram: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured; skipping send"
        )
        return None
    return token, chat_id


# ---------------------------------------------------------------- public API


async def send_digest(
    entries: list[DigestEntry],
    *,
    stats: dict[str, Any],
    dry_run: bool = False,
) -> bool:
    """Render and send the daily digest as a header message plus one message per job."""
    cfg = load()
    digest_settings = cfg.settings.digest

    ordered = sorted(entries, key=lambda e: e.score, reverse=True)
    total = len(ordered)
    shown_entries = ordered[: digest_settings.max_jobs]

    messages: list[tuple[str, dict[str, Any] | None]] = [
        (_render_header(stats, len(shown_entries), total), None)
    ]
    for entry in shown_entries:
        messages.append(
            (
                _render_entry(entry, digest_settings.include_draft_inline),
                _entry_keyboard(entry),
            )
        )

    if dry_run:
        log.info(
            "telegram dry_run digest:\n%s",
            "\n\n---\n\n".join(m for m, _ in messages),
        )
        return True

    creds = _resolve_credentials()
    if creds is None:
        return False
    token, chat_id = creds

    return await _send_all(token, chat_id, messages)


async def send_error(message: str) -> bool:
    """Send a single error alert message."""
    text = f"*{_escape('Upwork agent error')}*\n{_escape(message)}"
    text = _safe_truncate(text, MAX_MESSAGE_LEN)

    creds = _resolve_credentials()
    if creds is None:
        return False
    token, chat_id = creds

    return await _send_all(token, chat_id, [(text, None)])
