"""Tests for the read-only boundary against the Upwork MCP server (AGENTS.md rule 1).

This is the most important file in the suite. If this boundary fails, the agent can
take an action on the operator's live Upwork account — spend Connects, message a
client, submit work, or worse. Every test here backs that one property.
"""

from __future__ import annotations

import pytest

from agent.upwork.tools import (
    READ_ONLY_TOOLS,
    SERVER_PREFIX,
    WriteToolBlocked,
    SUBMISSION_CALLS,
    _WRITE_TOOLS,
    assert_read_only,
    audit_server_tools,
    bare_name,
    wire_name,
)


# ------------------------------------------------------------- denylist sweep


@pytest.mark.parametrize("name", sorted(_WRITE_TOOLS))
def test_every_denylisted_tool_is_blocked(name):
    """Every name the module knows to be a write tool must raise. Iterating the
    dict programmatically (not hardcoding names) means a newly added denylist
    entry is automatically covered by this test."""
    with pytest.raises(WriteToolBlocked):
        assert_read_only(name)


@pytest.mark.parametrize(
    "name",
    [
        "delete_account",
        "withdraw_proposal",
        "pay_invoice",
        "nonexistent_tool_xyz",
        "",
        "FIND_JOBS",  # case must not accidentally match
    ],
)
def test_unknown_tool_is_refused_by_default(name):
    """Fail-closed: a tool this module has never heard of must be refused, not
    allowed. This is the property that matters most — an unrecognised name must
    mean 'no', because Upwork adding a new write tool must never silently pass."""
    with pytest.raises(WriteToolBlocked):
        assert_read_only(name)


# ------------------------------------------------------------- allowlist sweep


@pytest.mark.parametrize("name", sorted(READ_ONLY_TOOLS))
def test_every_read_only_tool_passes(name):
    """Every allowlisted name must NOT raise."""
    assert_read_only(name)  # must not raise


def test_read_only_and_denylist_are_disjoint():
    """A tool cannot be simultaneously safe and dangerous. If a name ever ends up
    in both sets, assert_read_only's allowlist check happens first and would
    silently mask a write tool as read-only."""
    assert READ_ONLY_TOOLS.isdisjoint(_WRITE_TOOLS.keys())


# ------------------------------------------------------------- confirm_preview


def test_confirm_preview_blocked_and_mentions_connects():
    """confirm_preview is the single most dangerous tool in the surface: it submits
    a proposal, which spends the operator's Connects (real money) and risks an
    Upwork ban for automated submission. Assert this one explicitly by name, in
    addition to the programmatic sweep above, so a refactor of the denylist dict
    can't accidentally drop coverage of the worst case."""
    with pytest.raises(WriteToolBlocked) as excinfo:
        assert_read_only("confirm_preview")
    assert "Connects" in str(excinfo.value)


# ------------------------------------------------------------- audit_server_tools


def test_audit_reports_unseen_tools():
    advertised = ["find_jobs", "get_profile", "brand_new_tool", "another_new_one"]
    unseen = audit_server_tools(advertised)
    assert unseen == ["another_new_one", "brand_new_tool"]


def test_audit_empty_for_entirely_known_tools():
    advertised = list(READ_ONLY_TOOLS) + list(_WRITE_TOOLS)
    assert audit_server_tools(advertised) == []


def test_audit_empty_for_empty_input():
    assert audit_server_tools([]) == []


def test_audit_understands_the_server_prefix():
    """Upwork advertises `upwork__find_jobs`, not `find_jobs`.

    Getting this wrong makes every advertised tool look unrecognised, which buries
    a genuine new-tool warning in noise about tools we already classified.
    """
    advertised = [SERVER_PREFIX + n for n in list(READ_ONLY_TOOLS) + list(_WRITE_TOOLS)]
    assert audit_server_tools(advertised) == []


def test_audit_still_reports_a_prefixed_unknown():
    assert audit_server_tools([SERVER_PREFIX + "brand_new_tool"]) == ["brand_new_tool"]


# ------------------------------------------------------------- wire naming


@pytest.mark.parametrize("name", sorted(READ_ONLY_TOOLS))
def test_wire_name_prefixes_every_allowlisted_tool(name):
    assert wire_name(name) == SERVER_PREFIX + name


def test_wire_name_is_idempotent():
    """A name that already carries the prefix must not gain a second one."""
    assert wire_name(SERVER_PREFIX + "find_jobs") == SERVER_PREFIX + "find_jobs"


def test_bare_name_round_trips():
    for name in READ_ONLY_TOOLS:
        assert bare_name(wire_name(name)) == name


def test_bare_name_strips_only_one_prefix():
    """Guards fail-closed: a doubled prefix must not decay into an allowlisted name."""
    doubled = SERVER_PREFIX + SERVER_PREFIX + "confirm_preview"
    assert bare_name(doubled) == SERVER_PREFIX + "confirm_preview"
    with pytest.raises(WriteToolBlocked):
        assert_read_only(bare_name(doubled))


def test_prefixed_write_tool_is_still_refused():
    """The guard runs on bare names; a prefixed one misses the allowlist entirely."""
    with pytest.raises(WriteToolBlocked):
        assert_read_only(SERVER_PREFIX + "confirm_preview")


# ------------------------------------------------------------- exception shape


def test_write_tool_blocked_is_runtime_error_not_caught_broadly():
    """WriteToolBlocked must derive from RuntimeError and nothing narrower/quieter
    that the pipeline might catch-and-continue on (e.g. a bespoke "recoverable"
    exception hierarchy). A blocked write is a structural violation of AGENTS.md
    rule 1, not a retryable/log-and-continue failure — it must abort the run loudly
    so the operator finds out immediately, not months later in a log file."""
    assert issubclass(WriteToolBlocked, RuntimeError)
    # And it must not be a plain Exception masquerading as something more specific
    # that pipeline code might narrowly except-and-swallow, e.g. ValueError/KeyError.
    assert not issubclass(WriteToolBlocked, (ValueError, KeyError, TypeError))


# ------------------------------------------------- the live tool surface

# Every tool mcp.upwork.com advertised on 2026-09-06, verified against tools/list.
# Upwork changing this surface is the one way the allowlist goes stale silently, and
# it has happened once already: confirm_draft/get_draft became confirm_preview/
# get_preview and manage_proposals create started returning preview_id instead of
# draft_id, which broke submission at the confirm step with the allowlist none the
# wiser. audit_server_tools() exists for exactly this; pinning the list here means a
# rename is a red test rather than a failed submission in production.
#
# When this fails: check the new tool's schema, classify it into READ_ONLY_TOOLS or
# _WRITE_TOOLS deliberately, and update this list. Never classify by name alone.
_LIVE_TOOLS = [
    "boost_profile",
    "confirm_attachment_upload",
    "confirm_preview",
    "find_jobs",
    "find_saved_jobs",
    "get_account",
    "get_agency",
    "get_freelancer_dashboard",
    "get_freelancer_financials",
    "get_messages",
    "get_preview",
    "get_profile",
    "get_tool_help",
    "get_upload_status",
    "list_accounts",
    "list_contracts",
    "list_freelancer_proposals",
    "list_milestones",
    "list_offers",
    "manage_proposals",
    "respond_to_offer",
    "save_job",
    "send_message",
    "set_tool_mode",
    "set_tool_permission",
    "start_attachment_upload",
    "store_uploaded_files",
    "submit_milestones",
    "update_profile",
]


def test_every_live_tool_is_classified():
    assert audit_server_tools(_LIVE_TOOLS) == []


def test_the_live_surface_still_carries_the_submission_path():
    """A rename of either half breaks submission; catch it here, not at Accept."""
    for name, _action, _type in SUBMISSION_CALLS:
        assert name in _LIVE_TOOLS
