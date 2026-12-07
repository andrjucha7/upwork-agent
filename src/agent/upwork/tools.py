"""The boundary against the Upwork MCP server.

This module exists for one reason: to make it structurally impossible for the agent
to take an action on the operator's Upwork account, apart from the single action the
operator explicitly approved.

Two things are at stake. Submitting a proposal spends Connects, which is real money.
And a proposal is sent in the operator's name, so an unreviewed one is a reputational
cost that no rollback fixes.

There are therefore two separate gates, and they do not share an allowlist:

  - `assert_read_only` guards every ordinary call. It is unchanged and total: nothing
    outside READ_ONLY_TOOLS gets through it, including the submission tools.
  - `assert_submission` guards the one permitted write, proposal submission, and pins
    the exact (tool, action, entity type) triple rather than just a name.

Everything else — messaging clients, responding to offers, editing the profile,
submitting milestones, boosting — stays blocked with no path to reach it.

The allowlist is a hard-coded frozenset, not config. It is deliberately not loadable
from YAML: a config file is one careless edit away from authorising a write, and the
blast radius of that edit is the operator's account.

See AGENTS.md rule 1.
"""

from __future__ import annotations

# ---------------------------------------------------------------- wire naming
# Upwork namespaces every tool on the wire as `upwork__<name>`. The allowlist
# below is written in bare names so it stays readable and reviewable, and the
# prefix is applied only when a call actually goes out. Keeping the guard on the
# bare name means the security boundary never depends on string surgery: an
# unexpected name simply misses the allowlist and is refused.

SERVER_PREFIX = "upwork__"


def wire_name(name: str) -> str:
    """The name `tools/call` expects for an allowlisted tool."""
    return name if name.startswith(SERVER_PREFIX) else SERVER_PREFIX + name


def bare_name(name: str) -> str:
    """Strip one server prefix, for comparing advertised names to the allowlist."""
    return name[len(SERVER_PREFIX) :] if name.startswith(SERVER_PREFIX) else name


# ------------------------------------------------------------------- allowlist
# Verified against the live `tools/list` response from mcp.upwork.com.
# A tool is listed here only if it cannot mutate account state.

READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        # search and discovery — the actual job of this agent
        "find_jobs",
        "find_saved_jobs",
        # profile and account, read side
        "get_account",
        "get_agency",
        "get_profile",
        "get_freelancer_dashboard",
        "get_freelancer_financials",
        "list_accounts",
        # existing engagements, for dedupe and for the Connects budget
        "list_contracts",
        "list_freelancer_proposals",
        "list_milestones",
        "list_offers",
        # inbox, read side
        "get_messages",
        # a prepared preview; reading one is safe, confirming one is not
        "get_preview",
        # introspection
        "get_tool_help",
        "get_upload_status",
    }
)

# ------------------------------------------------------------------- denylist
# Not load-bearing — anything absent from READ_ONLY_TOOLS is refused regardless.
# It exists so that a denied call names *why* it is dangerous in the exception,
# and so that a future SDK rename shows up as a test failure rather than silence.

_WRITE_TOOLS: dict[str, str] = {
    # Upwork renamed the executor: confirm_draft/get_draft became
    # confirm_preview/get_preview, and manage_proposals create now returns a
    # preview_id rather than a draft_id. The old names are gone from tools/list, so
    # they are not listed here — an unknown name is refused by default anyway.
    "confirm_preview": "executes a prepared write — for a proposal, spends Connects",
    "manage_proposals": "withdraws or modifies live proposals",
    "send_message": "messages a client as the operator",
    "respond_to_offer": "accepts or declines a contract offer",
    "save_job": "mutates the operator's saved-jobs list",
    "submit_milestones": "submits work for payment",
    "boost_profile": "spends Connects on profile boosting",
    "update_profile": "edits the public profile",
    "start_attachment_upload": "uploads files to the operator's account",
    "confirm_attachment_upload": "uploads files to the operator's account",
    "store_uploaded_files": "uploads files to the operator's account",
    "set_tool_mode": "changes the MCP server's own write permissions",
    "set_tool_permission": "changes the MCP server's own write permissions",
}


class WriteToolBlocked(RuntimeError):
    """Raised when anything tries to call a tool that is not read-only.

    Deliberately not a subclass of anything the pipeline catches. A blocked write
    must abort the run loudly, not degrade into a warning.
    """


def assert_read_only(name: str) -> None:
    """Raise unless `name` is on the allowlist. Call before every MCP tool call."""
    if name in READ_ONLY_TOOLS:
        return

    if (reason := _WRITE_TOOLS.get(name)) is not None:
        raise WriteToolBlocked(
            f"Refusing to call Upwork MCP tool {name!r}: it {reason}. This is the "
            f"read-only path. The one permitted write is proposal submission, which "
            f"goes through UpworkClient.submit_proposal. See AGENTS.md rule 1."
        )

    # Unknown tool. Upwork may have added it since the allowlist was written, so it
    # is refused by default — an unrecognised tool is assumed to be a write.
    raise WriteToolBlocked(
        f"Refusing to call Upwork MCP tool {name!r}: it is not on the read-only "
        f"allowlist in src/agent/upwork/tools.py. If Upwork added a genuinely "
        f"read-only tool, add it there deliberately after checking its schema."
    )


# ---------------------------------------------------- the one permitted write
# Submitting a proposal the operator approved in Telegram is the single write this
# agent may perform. It is deliberately NOT an entry in READ_ONLY_TOOLS: the read
# path above must stay sealed, so `manage_proposals` and `confirm_preview` remain on
# the denylist and `assert_read_only` still refuses both.
#
# Guarding by tool name alone would be badly insufficient. `confirm_preview` is a
# universal executor — its `type` parameter accepts forty-four values including
# `profile_update_overview`, `contract_end`, `milestone_submit` and
# `profile_boost_create`. `manage_proposals` likewise covers `withdraw`,
# `decline_invitation` and `send_proposal`. So the guard pins the full triple of
# name, action and (where the tool has one) entity type.
#
# See AGENTS.md rule 1.

SUBMISSION_CALLS: frozenset[tuple[str, str, str | None]] = frozenset(
    {
        # Builds a preview and returns a preview_id. Spends nothing.
        ("manage_proposals", "create", None),
        # Executes that preview. This is the call that spends Connects.
        ("confirm_preview", "confirm", "proposal"),
    }
)


class SubmissionBlocked(RuntimeError):
    """Raised when a write is attempted outside the one permitted submission path.

    Like WriteToolBlocked, deliberately not a subclass of anything the pipeline
    catches: a guard that degrades into a warning is not a guard.
    """


def assert_submission(name: str, action: str, type_: str | None = None) -> None:
    """Raise unless (name, action, type_) is exactly a permitted submission call.

    Call before every write. `type_` is the `params.type` of a confirm_preview call
    and None for tools that have no entity type.
    """
    if (name, action, type_) in SUBMISSION_CALLS:
        return

    raise SubmissionBlocked(
        f"Refusing Upwork write {name!r} action={action!r} type={type_!r}: the only "
        f"permitted writes are {sorted(SUBMISSION_CALLS)}. Proposal submission is the "
        f"single write this agent may perform, and only for a proposal the operator "
        f"approved in Telegram. See AGENTS.md rule 1."
    )


def audit_server_tools(advertised: list[str]) -> list[str]:
    """Return advertised tool names this module has never seen.

    Called once per session against `tools/list`. Upwork changing its tool surface
    is the one way the allowlist silently goes stale, so the run logs it rather
    than discovering it months later.
    """
    known = READ_ONLY_TOOLS | _WRITE_TOOLS.keys()
    return sorted({bare_name(n) for n in advertised} - known)
