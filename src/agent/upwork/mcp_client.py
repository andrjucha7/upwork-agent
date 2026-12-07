"""The only path from this agent to Upwork.

Every call goes through `UpworkClient.call`, which runs `assert_read_only` first.
There is deliberately no way to reach `session.call_tool` from outside this module.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import AsyncExitStack, asynccontextmanager
from collections.abc import AsyncIterator
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    create_oauth_metadata_request,
    handle_auth_metadata_response,
    handle_protected_resource_response,
)
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import TextContent

from ..config import UPWORK_MCP_URL, load
from ..errors import find, unwrap
from . import compat as _compat  # noqa: F401  — patches SDK models on import
from .auth import AuthorizationRequired, build_provider
from .models import ConnectsStatus, Job, SearchPage, SubmissionOutcome
from .tools import (
    SubmissionBlocked,
    assert_read_only,
    assert_submission,
    audit_server_tools,
    wire_name,
)

log = logging.getLogger(__name__)

# Upwork's search can be slow under load, and a batch job would rather wait than
# lose the run. The default 30s was not enough in practice.
_TIMEOUT = httpx2.Timeout(120.0, connect=30.0)

# Upwork's documented cover-letter cap. Exceeding it is rejected, not truncated.
_MAX_COVER_LETTER = 5000


class UpworkError(RuntimeError):
    """An MCP tool returned is_error, or a payload we could not read."""


class UpworkClient:
    def __init__(self, session: ClientSession, org_uid: str) -> None:
        self._session = session
        self._org_uid = org_uid

    # -- the boundary ------------------------------------------------------

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call a read-only Upwork MCP tool. Raises for anything else."""
        assert_read_only(name)  # must be the first statement; see AGENTS.md rule 1
        return await self._invoke(name, arguments)

    async def _invoke(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Transport only. Private, and unguarded on purpose.

        Every caller must have passed `assert_read_only` or `assert_submission`
        first. There are exactly two callers in this module and there must never be
        a third outside it.
        """
        result = await self._session.call_tool(wire_name(name), arguments)

        if getattr(result, "is_error", False):
            raise UpworkError(f"{name} failed: {_text_of(result)[:500]}")

        # Upwork returns JSON as a text content block. structured_content is set on
        # some tools and not others, so fall back rather than depending on it.
        if structured := getattr(result, "structured_content", None):
            return structured
        text = _text_of(result)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise UpworkError(f"{name} returned non-JSON: {text[:300]}") from exc

    # -- job search --------------------------------------------------------

    async def search(
        self, params: dict[str, Any], *, source_search: str | None = None
    ) -> SearchPage:
        raw = await self.call(
            "find_jobs",
            {"action": "search", "org_uid": self._org_uid, "params": params},
        )
        return SearchPage.parse(raw, source_search=source_search)

    async def search_all(
        self, params: dict[str, Any], *, max_pages: int = 1, source_search: str | None = None
    ) -> list[Job]:
        """Paginate a search. Stops at max_pages or when Upwork says there is no more.

        There is no server-side date filter, so freshness is handled by `sort:
        recency` plus a small page budget rather than by asking for a window.
        """
        jobs: list[Job] = []
        cursor: str | None = None
        for page in range(max_pages):
            page_params = dict(params)
            if cursor:
                page_params["cursor"] = cursor
            result = await self.search(page_params, source_search=source_search)
            jobs.extend(result.jobs)
            if not result.has_next or not result.cursor:
                break
            cursor = result.cursor
            log.debug("search %s: page %d done, continuing", source_search, page + 1)
        return jobs

    async def job_detail(self, job: Job) -> tuple[Job, ConnectsStatus]:
        """Fetch the full posting. Search only returns a truncated snippet.

        Also the only place Upwork reports the Connects cost of applying, which is
        why the Connects figures in the digest are exact rather than estimated.
        """
        raw = await self.call(
            "find_jobs",
            {
                "action": "get",
                "org_uid": self._org_uid,
                "params": {"job_id": job.upwork_job_id},
            },
        )
        status = ConnectsStatus(
            balance=raw.get("connects_balance"), cost_for_job=raw.get("connects_cost")
        )
        return job.merge_detail(raw), status

    # -- account -----------------------------------------------------------

    async def profile(self) -> dict[str, Any]:
        # `action` is required by the schema even though "get" is the only thing
        # this agent ever wants; omitting it fails with "action is required".
        return await self.call(
            "get_profile", {"action": "get", "org_uid": self._org_uid, "params": {}}
        )

    async def submitted_job_ids(self) -> set[str]:
        """Jobs the operator already applied to, so the digest never re-suggests one.

        The operator applies by hand, so Upwork is the source of truth for what was
        actually sent — the local `proposals` table only knows what was drafted.
        """
        try:
            raw = await self.call(
                "list_freelancer_proposals",
                {"action": "list", "org_uid": self._org_uid, "params": {}},
            )
        except UpworkError as exc:
            log.warning("could not list existing proposals (%s); dedupe is local only", exc)
            return set()

        ids: set[str] = set()
        for item in _walk_dicts(raw):
            for key in ("job_id", "jobId", "job_ciphertext"):
                if value := item.get(key):
                    ids.add(str(value).lstrip("~"))
        return ids

    # -- the one permitted write -------------------------------------------

    async def submit_proposal(
        self,
        *,
        job_reference: str,
        cover_letter: str,
        charged_amount: float,
        answers: list[dict[str, str]] | None = None,
    ) -> SubmissionOutcome:
        """Submit a proposal the operator approved in Telegram. Spends Connects.

        This is the only write this agent performs, and the only caller of
        `assert_submission`. Three properties make it safe to have at all:

        1. It is gated on `settings.submission.enabled`, which defaults to False.
        2. Both calls are checked against the exact (tool, action, type) triple, so
           `confirm_preview` cannot be steered into editing the profile or ending a
           contract — the forty-three other things its `type` parameter accepts.
        3. The `preview_id` handed to `confirm_preview` comes from the `create`
           response in *this* call and is never a parameter. There is no way to ask
           this method to confirm some other preview.

        Returns an outcome rather than raising for the expected stops: Upwork needing
        screening answers, or Connects, or reporting an existing application. Those
        are all "a human must do something", not failures.
        """
        cfg = load()
        if not cfg.settings.submission.enabled:
            raise SubmissionBlocked(
                "Proposal submission is disabled. Set submission.enabled: true in the "
                "settings file to allow it. Nothing was sent to Upwork."
            )

        # Upwork truncates nothing: an over-long letter is rejected outright, and
        # silently trimming the operator's words would be worse than refusing.
        if len(cover_letter) > _MAX_COVER_LETTER:
            return SubmissionOutcome(
                status="failed",
                message=(
                    f"The cover letter is {len(cover_letter)} characters; Upwork's "
                    f"limit is {_MAX_COVER_LETTER}. Shorten it and try again."
                ),
            )

        # Mandatory per Upwork's own tool help: calling create when an invitation or
        # prior proposal exists is rejected as VJ-JA-10 and wastes the attempt. Both
        # of these are read-only and go through the ordinary allowlisted path.
        if await self._already_applied(job_reference):
            return SubmissionOutcome(
                status="already_applied",
                message=(
                    "Upwork already has an invitation or proposal from you for this "
                    "job, so a new one would be rejected. Handle it on upwork.com."
                ),
            )

        # Step 1: build the preview. This spends nothing and is reversible by doing
        # nothing — the preview simply expires unconfirmed. Upwork holds one pending
        # preview per action type, so a second `create` replaces this one rather than
        # queueing; the bot dispatches taps sequentially, so nothing here races.
        assert_submission("manage_proposals", "create")
        params: dict[str, Any] = {
            "job_reference": job_reference,
            "cover_letter": cover_letter,
            "charged_amount": charged_amount,
        }
        if answers:
            params["answers"] = answers
        # boost_connects is deliberately never sent: boosting is a separate Connects
        # bid and nobody approved spending on it.

        try:
            preview = await self._invoke(
                "manage_proposals",
                {"action": "create", "org_uid": self._org_uid, "params": params},
            )
        except UpworkError as exc:
            return _outcome_from_create_error(str(exc))

        stop = _stop_before_confirming(preview, answered=bool(answers))
        if stop is not None:
            return stop

        preview_id = _first_value(preview, "preview_id", "previewId")
        if not preview_id:
            return SubmissionOutcome(
                status="failed",
                message="Upwork returned no preview_id, so there is nothing to confirm.",
            )

        # Step 2: execute that preview, and only that preview. This is the call that
        # spends the operator's Connects. `confirm_preview` takes no payload beyond
        # the id — Upwork executes the params it stored at create time, so what is
        # confirmed is exactly what step 1 previewed.
        assert_submission("confirm_preview", "confirm", "proposal")
        try:
            confirmed = await self._invoke(
                "confirm_preview",
                {
                    "action": "confirm",
                    "org_uid": self._org_uid,
                    "params": {"type": "proposal", "preview_id": str(preview_id)},
                },
            )
        except UpworkError as exc:
            return SubmissionOutcome(
                status="failed",
                message=f"The preview was built but Upwork refused to submit it: {exc}",
                connects_cost=_first_int(preview, "connects_cost", "connectsCost"),
            )

        cost = _first_int(preview, "connects_cost", "connectsCost")
        return SubmissionOutcome(
            status="submitted",
            message="Submitted. Upwork shows it as Pending.",
            upwork_proposal_id=_str_or_none(
                _first_value(confirmed, "proposal_id", "proposalId", "id")
            ),
            connects_cost=cost,
            connects_balance=_first_int(preview, "connects_balance", "connectsBalance"),
        )

    async def _already_applied(self, job_reference: str) -> bool:
        """True if an invitation or prior proposal exists for this job.

        Fails open: if the check itself errors we let the submission proceed, because
        Upwork will reject a duplicate anyway and a transient read failure should not
        silently block the operator's approved action.
        """
        wanted = str(job_reference).lstrip("~")
        for action in ("invitations", "list"):
            try:
                raw = await self.call(
                    "list_freelancer_proposals",
                    {"action": action, "org_uid": self._org_uid, "params": {}},
                )
            except UpworkError as exc:
                log.warning("pre-submit %s check failed (%s); proceeding", action, exc)
                continue
            for item in _walk_dicts(raw):
                for key in ("job_id", "jobId", "job_reference", "job_ciphertext"):
                    if (value := item.get(key)) and str(value).lstrip("~") == wanted:
                        return True
        return False


# ---------------------------------------------------------------------- helpers


def _first_value(payload: Any, *keys: str) -> Any:
    """First value found under any of `keys`, at any depth. Upwork nests unevenly."""
    for item in _walk_dicts(payload):
        for key in keys:
            if (value := item.get(key)) not in (None, ""):
                return value
    return None


def _first_int(payload: Any, *keys: str) -> int | None:
    value = _first_value(payload, *keys)
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _str_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


def _stop_before_confirming(
    preview: dict[str, Any], *, answered: bool
) -> SubmissionOutcome | None:
    """Reasons not to spend Connects, read off the free `create` preview.

    Returning None means the preview looks submittable. Everything here is a case
    where confirming would either fail or commit the operator to something they have
    not seen.
    """
    questions = _screening_questions(preview)
    if questions and not answered:
        # Rule 2: we cannot invent answers on the operator's behalf, and a proposal
        # missing them is an instant rejection.
        return SubmissionOutcome(
            status="needs_answers",
            message="This job has screening questions that must be answered first.",
            screening_questions=questions,
            connects_cost=_first_int(preview, "connects_cost", "connectsCost"),
            connects_balance=_first_int(preview, "connects_balance", "connectsBalance"),
        )

    cost = _first_int(preview, "connects_cost", "connectsCost")
    balance = _first_int(preview, "connects_balance", "connectsBalance")
    if cost is not None and balance is not None and balance < cost:
        return SubmissionOutcome(
            status="insufficient_connects",
            message=f"This costs {cost} Connects and the balance is {balance}.",
            connects_cost=cost,
            connects_balance=balance,
            purchase_url=_str_or_none(_first_value(preview, "purchase_url", "purchaseUrl")),
        )

    # Upwork states outright whether the account may apply; respect it rather than
    # inferring from the fields above.
    can_apply = _first_value(preview, "can_apply", "canApply")
    if can_apply is False:
        return SubmissionOutcome(
            status="failed",
            message="Upwork says this account cannot apply to this job.",
            connects_cost=cost,
            connects_balance=balance,
        )
    return None


def _screening_questions(preview: dict[str, Any]) -> list[str]:
    raw = _first_value(preview, "screening_questions", "screeningQuestions")
    if not isinstance(raw, list):
        return []
    questions: list[str] = []
    for entry in raw:
        if isinstance(entry, str):
            questions.append(entry)
        elif isinstance(entry, dict):
            if text := entry.get("question") or entry.get("text"):
                questions.append(str(text))
    return questions


def _outcome_from_create_error(error: str) -> SubmissionOutcome:
    """Classify a `create` failure so the bot can say something useful."""
    lowered = error.lower()
    if "vj-ja-10" in lowered or "already" in lowered:
        return SubmissionOutcome(
            status="already_applied",
            message=f"Upwork rejected the draft as a duplicate application: {error}",
        )
    if "policy" in lowered and "acknowledge" in lowered:
        return SubmissionOutcome(
            status="policy_required",
            message=(
                "Upwork wants its disintermediation policy acknowledged before you "
                f"can submit. Do that on upwork.com, then tap Accept again: {error}"
            ),
        )
    if "connect" in lowered:
        return SubmissionOutcome(status="insufficient_connects", message=error)
    return SubmissionOutcome(status="failed", message=error)


def _text_of(result: Any) -> str:
    parts = [c.text for c in getattr(result, "content", []) if isinstance(c, TextContent)]
    return "\n".join(parts)


def _walk_dicts(node: Any) -> list[dict[str, Any]]:
    """Flatten nested MCP payloads. Upwork nests proposals differently per tool."""
    found: list[dict[str, Any]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            found.append(current)
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return found


# ------------------------------------------------------------------- lifecycle


# An expiry already in the past. Handing this to the provider makes it spend the
# refresh token *before* its first request rather than presenting an access token
# and finding out from a 401 — which is the one case the SDK cannot recover from.
_REFRESH_NOW = 0.0


async def _discover_oauth_metadata() -> tuple[Any | None, str | None]:
    """Find Upwork's real token endpoint, the way the SDK's full flow does.

    The third and worst of the SDK's reloaded-grant gaps. `_refresh_token` uses
    `oauth_metadata.token_endpoint` when it has one and otherwise *guesses*
    `<server>/token` — and `_initialize` restores tokens and client info but not
    `oauth_metadata`, which is only ever populated by the discovery step of a full
    browser flow. So in a fresh process the guess is all there is, and against
    Upwork it 404s. Every refresh from every cron container has been failing on a
    wrong URL, with a valid refresh token, since the first deploy.

    Doing discovery here costs two GETs and makes the refresh work from cold. It
    is the SDK's own url-builders and response handlers, so it stays correct if
    Upwork moves its endpoints; only the SDK's decision not to persist the result
    is being worked around. Returns (metadata, auth_server_url), either of which
    may be None — a failure here is not fatal, it just leaves the SDK where it
    already was.
    """
    auth_server_url: str | None = None
    # A client with no `auth=`: routing discovery through the authenticated one
    # would re-enter the very auth flow this is meant to prepare.
    async with create_mcp_http_client(timeout=_TIMEOUT) as http:
        prm = None
        for url in build_protected_resource_metadata_discovery_urls(None, UPWORK_MCP_URL):
            try:
                response = await http.send(create_oauth_metadata_request(url))
            except Exception as exc:  # noqa: BLE001 — discovery is best-effort
                log.debug("resource metadata discovery failed at %s: %s", url, unwrap(exc))
                continue
            if prm := await handle_protected_resource_response(response):
                break

        if prm and prm.authorization_servers:
            auth_server_url = str(prm.authorization_servers[0])

        for url in build_oauth_authorization_server_metadata_discovery_urls(
            auth_server_url, UPWORK_MCP_URL
        ):
            try:
                response = await http.send(create_oauth_metadata_request(url))
            except Exception as exc:  # noqa: BLE001
                log.debug("server metadata discovery failed at %s: %s", url, unwrap(exc))
                continue
            keep_looking, metadata = await handle_auth_metadata_response(response)
            if metadata is not None:
                return metadata, auth_server_url
            if not keep_looking:
                break

    return None, auth_server_url


async def _open_session(
    stack: AsyncExitStack,
    storage,
    cfg,
    *,
    interactive: bool,
    expiry: float | None,
) -> UpworkClient:
    """Build the provider, open the transport, and hand back a ready client."""
    provider = build_provider(
        storage,
        port=cfg.env.oauth_callback_port,
        interactive=interactive,
        bind=cfg.env.oauth_callback_bind,
    )

    # Hand the provider the access-token expiry it cannot rebuild for itself. Its
    # `_initialize` reloads the tokens but not `token_expiry_time`, and an unset
    # expiry counts as valid, so without this every fresh process sends a stale
    # access token, takes a 401, and goes to the full browser flow — which on cron
    # is the "authorization has expired" error, with an unused refresh token
    # sitting in the database. Setting the attribute before the first request is
    # enough: `_initialize` does not overwrite it.
    provider.context.token_expiry_time = expiry

    # And the token endpoint it cannot rebuild either. Without this the refresh
    # below goes to a guessed URL that 404s, which is what turned every expired
    # access token into a demand for the browser. Best-effort: if discovery fails
    # the provider is no worse off than it was.
    try:
        metadata, auth_server_url = await _discover_oauth_metadata()
    except Exception as exc:  # noqa: BLE001
        log.warning("OAuth discovery failed; a token refresh may not work: %s", unwrap(exc))
    else:
        if metadata is not None:
            provider.context.oauth_metadata = metadata
        if auth_server_url:
            provider.context.auth_server_url = auth_server_url

    http_client = await stack.enter_async_context(
        create_mcp_http_client(auth=provider, timeout=_TIMEOUT)
    )
    # TransportStreams is a bare (read, write) tuple alias in SDK 2.0, not an
    # object with named attributes. 1.x examples that use `.read_stream` fail here.
    read_stream, write_stream = await stack.enter_async_context(
        streamable_http_client(UPWORK_MCP_URL, http_client=http_client)
    )
    session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
    await session.initialize()

    advertised = [t.name for t in (await session.list_tools()).tools]
    if unknown := audit_server_tools(advertised):
        # Not fatal, but the allowlist is now stale and someone should look.
        log.warning(
            "Upwork advertises tools this agent does not classify: %s. "
            "They are refused by default; review src/agent/upwork/tools.py.",
            ", ".join(unknown),
        )

    org_uid = cfg.env.upwork_org_uid
    if not org_uid:
        accounts = await UpworkClient(session, "").call("list_accounts", {})
        org_uid = _first_org_uid(accounts)
        log.info("resolved org_uid %s; set UPWORK_ORG_UID to skip this", org_uid)

    return UpworkClient(session, org_uid)


@asynccontextmanager
async def connect_upwork(conn, *, interactive: bool = False) -> AsyncIterator[UpworkClient]:
    """Open an authenticated MCP session. `conn` is the psycopg connection.

    Token storage is in Postgres rather than on disk so a container rebuild does
    not cost another browser round-trip.

    Opening is attempted twice, because the SDK has a second blind spot next to
    the unrestored expiry: if the access token it presents is refused, it goes
    straight to the full browser flow and never tries the refresh token, even
    though it is holding one. Any expiry we computed is a guess about Upwork's
    intentions — the token can be revoked early, `expires_in` can be missing, and
    clocks drift — so a first attempt that ends in `AuthorizationRequired` is
    retried once with the expiry forced into the past, which is the only way to
    make the SDK refresh. The retry costs one token call and only happens on a
    path that was already about to fail.
    """
    from ..db import PostgresTokenStorage

    cfg = load()
    storage = PostgresTokenStorage(conn, UPWORK_MCP_URL)
    expiry = await storage.access_token_expiry()
    # If the stored expiry is already past, the first attempt refreshes on its own
    # and a second would only replay the same rejection.
    refreshed_on_first_try = expiry is not None and expiry <= time.time()

    stack = AsyncExitStack()
    try:
        try:
            client = await _open_session(
                stack, storage, cfg, interactive=interactive, expiry=expiry
            )
        except BaseException as exc:
            await stack.aclose()
            if (
                interactive
                or refreshed_on_first_try
                or find(exc, AuthorizationRequired) is None
            ):
                raise
            log.warning(
                "Upwork refused the stored access token; retrying with the refresh "
                "token. Original failure: %s",
                unwrap(exc),
            )
            stack = AsyncExitStack()
            try:
                client = await _open_session(
                    stack, storage, cfg, interactive=interactive, expiry=_REFRESH_NOW
                )
            except BaseException as retry_exc:
                await stack.aclose()
                if find(retry_exc, AuthorizationRequired) is not None:
                    raise AuthorizationRequired(
                        "Upwork rejected both the stored access token and the refresh "
                        "token, so this agent has no usable grant left. Re-authorize "
                        "with `agent auth` (see docs/deploy-vps.md for the SSH "
                        "tunnel), then the cron job will resume."
                    ) from retry_exc
                raise
        yield client
    finally:
        await stack.aclose()


def _first_org_uid(accounts: dict[str, Any]) -> str:
    for account in accounts.get("accounts") or []:
        if uid := account.get("org_uid"):
            return str(uid)
    raise UpworkError("list_accounts returned no org_uid")
