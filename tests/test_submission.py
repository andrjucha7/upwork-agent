"""Tests for the one permitted write: proposal submission (AGENTS.md rule 1).

This file matters as much as test_tools.py. The read-only boundary is a wall; this
is the single door in it. Every test here asks one of two questions: can the door be
pushed wider than proposal submission, and can it open when nobody tapped Accept.

The most important case is `confirm_preview`. Its `type` parameter accepts forty-four
entity types — profile edits, contract termination, milestone submission, profile
boosts that spend Connects. Guarding it by tool name alone would authorise all of
them, so the guard pins the whole (tool, action, type) triple.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent.upwork.models import SubmissionOutcome
from agent.upwork.tools import (
    SUBMISSION_CALLS,
    SubmissionBlocked,
    WriteToolBlocked,
    assert_read_only,
    assert_submission,
)


# ------------------------------------------------------------------ the guard


def test_the_two_permitted_calls_pass():
    assert_submission("manage_proposals", "create")
    assert_submission("confirm_preview", "confirm", "proposal")


def test_only_two_calls_are_permitted():
    """A tripwire: widening SUBMISSION_CALLS must be a deliberate, reviewed act."""
    assert SUBMISSION_CALLS == frozenset(
        {("manage_proposals", "create", None), ("confirm_preview", "confirm", "proposal")}
    )


# Every other `type` confirm_preview accepts. Each one is a real capability that must
# stay closed: profile rewrites, ending a contract, submitting work for payment,
# spending Connects on a boost.
_OTHER_CONFIRM_TYPES = [
    "job_posting",
    "profile_update_overview",
    "profile_update_title",
    "profile_set_skills",
    "profile_boost_create",
    "contract_end",
    "contract_pause",
    "contract_proposal",
    "milestone_submit",
    "milestone_create",
    "offer_decline",
    "proposal_withdraw",
    "proposal_accept_invitation",
    "proposal_decline_invitation",
    "account_update_location",
]


@pytest.mark.parametrize("type_", _OTHER_CONFIRM_TYPES)
def test_confirm_preview_is_refused_for_every_other_type(type_):
    with pytest.raises(SubmissionBlocked):
        assert_submission("confirm_preview", "confirm", type_)


def test_confirm_preview_without_a_type_is_refused():
    """`type` is required by Upwork; a missing one must not fall through as None."""
    with pytest.raises(SubmissionBlocked):
        assert_submission("confirm_preview", "confirm")


@pytest.mark.parametrize(
    "action", ["withdraw", "decline_invitation", "accept_invitation", "send_proposal",
               "edit_terms", "acknowledge_policy"]
)
def test_manage_proposals_is_refused_for_every_other_action(action):
    with pytest.raises(SubmissionBlocked):
        assert_submission("manage_proposals", action)


def test_manage_proposals_create_with_a_type_is_refused():
    """The triple is exact — a create call does not carry an entity type."""
    with pytest.raises(SubmissionBlocked):
        assert_submission("manage_proposals", "create", "proposal")


@pytest.mark.parametrize("name", ["send_message", "update_profile", "respond_to_offer"])
def test_other_write_tools_have_no_submission_path(name):
    with pytest.raises(SubmissionBlocked):
        assert_submission(name, "create")


def test_the_read_path_still_refuses_both_submission_tools():
    """The two gates are independent. Opening this one must not open that one."""
    for name in ("manage_proposals", "confirm_preview"):
        with pytest.raises(WriteToolBlocked):
            assert_read_only(name)


# ------------------------------------------------------- the submission flow


class _Result:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.structured_content = payload
        self.is_error = False
        self.content: list[Any] = []


class FakeSession:
    """Records every tool call and replays scripted responses by tool name."""

    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> _Result:
        self.calls.append((name, arguments))
        bare = name.removeprefix("upwork__")
        return _Result(self._responses.get(bare, {}))

    def called(self, bare_name: str) -> bool:
        return any(n == f"upwork__{bare_name}" for n, _ in self.calls)


def _client(monkeypatch, responses, *, enabled=True):
    from agent.upwork import mcp_client

    class _Sub:
        def __init__(self):
            self.enabled = enabled
            self.max_per_day = 10
            self.max_connects_per_day = 60

    class _Settings:
        submission = _Sub()

    class _Cfg:
        settings = _Settings()

    monkeypatch.setattr(mcp_client, "load", lambda: _Cfg())
    session = FakeSession(responses)
    return mcp_client.UpworkClient(session, "org-1"), session


_NO_PRIOR = {"list_freelancer_proposals": {"proposals": []}}


def _preview(**over: Any) -> dict[str, Any]:
    base = {
        "preview_id": "preview-123",
        "connects_cost": 12,
        "connects_balance": 90,
        "can_apply": True,
    }
    return {**base, **over}


@pytest.mark.asyncio
async def test_disabled_submission_never_touches_the_network(monkeypatch):
    client, session = _client(monkeypatch, _NO_PRIOR, enabled=False)
    with pytest.raises(SubmissionBlocked):
        await client.submit_proposal(
            job_reference="123", cover_letter="hi", charged_amount=55
        )
    assert session.calls == []


@pytest.mark.asyncio
async def test_happy_path_creates_then_confirms(monkeypatch):
    client, session = _client(
        monkeypatch,
        {
            **_NO_PRIOR,
            "manage_proposals": _preview(),
            "confirm_preview": {"proposal_id": "~0199"},
        },
    )
    outcome = await client.submit_proposal(
        job_reference="123", cover_letter="hi", charged_amount=55
    )
    assert outcome.status == "submitted"
    assert outcome.upwork_proposal_id == "~0199"
    assert outcome.connects_cost == 12
    assert session.called("manage_proposals")
    assert session.called("confirm_preview")


@pytest.mark.asyncio
async def test_confirm_uses_the_preview_id_create_returned(monkeypatch):
    """The core containment property: preview_id is never caller-supplied."""
    client, session = _client(
        monkeypatch,
        {**_NO_PRIOR, "manage_proposals": _preview(preview_id="server-issued-77"),
         "confirm_preview": {"proposal_id": "p1"}},
    )
    await client.submit_proposal(
        job_reference="123", cover_letter="hi", charged_amount=55
    )
    confirm = next(a for n, a in session.calls if n == "upwork__confirm_preview")
    assert confirm["params"]["preview_id"] == "server-issued-77"
    assert confirm["params"]["type"] == "proposal"
    assert confirm["action"] == "confirm"


@pytest.mark.asyncio
async def test_screening_questions_stop_before_confirming(monkeypatch):
    """No Connects may be spent on a proposal that would be discarded unread."""
    client, session = _client(
        monkeypatch,
        {
            **_NO_PRIOR,
            "manage_proposals": _preview(
                screening_questions=[
                    {"question": "Years with n8n?"},
                    {"question": "Timezone?"},
                ]
            ),
        },
    )
    outcome = await client.submit_proposal(
        job_reference="123", cover_letter="hi", charged_amount=55
    )
    assert outcome.status == "needs_answers"
    assert outcome.screening_questions == ["Years with n8n?", "Timezone?"]
    assert not session.called("confirm_preview")


@pytest.mark.asyncio
async def test_answered_screening_questions_do_confirm(monkeypatch):
    client, session = _client(
        monkeypatch,
        {
            **_NO_PRIOR,
            "manage_proposals": _preview(screening_questions=[{"question": "Timezone?"}]),
            "confirm_preview": {"proposal_id": "p2"},
        },
    )
    outcome = await client.submit_proposal(
        job_reference="123",
        cover_letter="hi",
        charged_amount=55,
        answers=[{"question": "Timezone?", "answer": "CET"}],
    )
    assert outcome.status == "submitted"
    create = next(a for n, a in session.calls if n == "upwork__manage_proposals")
    assert create["params"]["answers"] == [{"question": "Timezone?", "answer": "CET"}]


@pytest.mark.asyncio
async def test_insufficient_connects_stops_before_confirming(monkeypatch):
    client, session = _client(
        monkeypatch,
        {**_NO_PRIOR, "manage_proposals": _preview(connects_cost=40, connects_balance=10)},
    )
    outcome = await client.submit_proposal(
        job_reference="123", cover_letter="hi", charged_amount=55
    )
    assert outcome.status == "insufficient_connects"
    assert not session.called("confirm_preview")


@pytest.mark.asyncio
async def test_cannot_apply_stops_before_confirming(monkeypatch):
    client, session = _client(
        monkeypatch, {**_NO_PRIOR, "manage_proposals": _preview(can_apply=False)}
    )
    outcome = await client.submit_proposal(
        job_reference="123", cover_letter="hi", charged_amount=55
    )
    assert outcome.status == "failed"
    assert not session.called("confirm_preview")


@pytest.mark.asyncio
async def test_existing_proposal_blocks_before_create(monkeypatch):
    """Upwork rejects a duplicate as VJ-JA-10; catch it before wasting the attempt."""
    client, session = _client(
        monkeypatch,
        {"list_freelancer_proposals": {"proposals": [{"job_id": "123"}]}},
    )
    outcome = await client.submit_proposal(
        job_reference="123", cover_letter="hi", charged_amount=55
    )
    assert outcome.status == "already_applied"
    assert not session.called("manage_proposals")


@pytest.mark.asyncio
async def test_overlong_cover_letter_is_refused_offline(monkeypatch):
    client, session = _client(monkeypatch, _NO_PRIOR)
    outcome = await client.submit_proposal(
        job_reference="123", cover_letter="x" * 5001, charged_amount=55
    )
    assert outcome.status == "failed"
    assert "5000" in outcome.message
    assert session.calls == []


@pytest.mark.asyncio
async def test_boost_connects_is_never_sent(monkeypatch):
    """Boosting is a separate Connects bid nobody approved."""
    client, session = _client(
        monkeypatch,
        {**_NO_PRIOR, "manage_proposals": _preview(), "confirm_preview": {"proposal_id": "p"}},
    )
    await client.submit_proposal(
        job_reference="123", cover_letter="hi", charged_amount=55
    )
    create = next(a for n, a in session.calls if n == "upwork__manage_proposals")
    assert "boost_connects" not in create["params"]


def test_outcome_ok_only_for_submitted():
    assert SubmissionOutcome(status="submitted", message="").ok
    for status in ("needs_answers", "insufficient_connects", "already_applied", "failed"):
        assert not SubmissionOutcome(status=status, message="").ok
