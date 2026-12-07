"""What `connect_upwork` does when Upwork will not accept the stored token.

The MCP SDK has two independent blind spots around a reloaded grant, and the agent
runs headless, so both of them surface as the same unhelpful sentence at 05:00:
"authorization has expired". They are:

1. `_initialize()` reloads the tokens but not `token_expiry_time`, and an unset
   expiry reads as valid — covered by `test_token_storage.py`, which checks the
   expiry the provider gets primed with.
2. If the access token it presents is refused anyway, the SDK goes straight to the
   full browser flow and never spends the refresh token it is holding.

These tests cover the second. Any expiry computed from `expires_in` is a guess —
Upwork can revoke early, the field can be missing, clocks drift — so being wrong
about it must cost a refresh, not the operator's morning.
"""

from __future__ import annotations

import httpx2
import pytest

from agent.upwork import mcp_client
from agent.upwork.auth import AuthorizationRequired


class _Recorder:
    """Stands in for `_open_session`, recording the expiry each attempt was given."""

    def __init__(self, *, failures: list[BaseException | None]) -> None:
        self._failures = failures
        self.expiries: list[float | None] = []

    async def __call__(self, stack, storage, cfg, *, interactive, expiry):
        self.expiries.append(expiry)
        outcome = self._failures[len(self.expiries) - 1]
        if outcome is not None:
            raise outcome
        return "client"


def _as_transport_error(exc: BaseException) -> BaseException:
    """Wrap like the transport does: anyio hands us a group, never the exception."""
    return ExceptionGroup("unhandled errors in a TaskGroup (1 sub-exception)", [exc])


@pytest.fixture
def patched(monkeypatch):
    """Neutralise everything `connect_upwork` touches except the retry logic."""

    def install(recorder, *, stored_expiry):
        class _Storage:
            async def access_token_expiry(self):
                return stored_expiry

        monkeypatch.setattr(mcp_client, "_open_session", recorder)
        monkeypatch.setattr(mcp_client, "load", lambda: object())
        monkeypatch.setattr(
            "agent.db.PostgresTokenStorage", lambda conn, url: _Storage()
        )
        return recorder

    return install


# --------------------------------------------------------------- the happy path


async def test_a_working_token_is_used_once_and_not_refreshed(patched):
    """The retry must be invisible when nothing is wrong: one attempt, no refresh."""
    recorder = patched(_Recorder(failures=[None]), stored_expiry=2_000_000_000.0)

    async with mcp_client.connect_upwork(None) as client:
        assert client == "client"

    assert recorder.expiries == [2_000_000_000.0]


# ------------------------------------------------------------------- the retry


async def test_a_refused_access_token_is_retried_with_the_refresh_token(patched):
    """The case that cost two mornings.

    The stored expiry says the access token is good, Upwork disagrees, and the SDK
    answers a 401 by reaching for the browser. Forcing the expiry into the past is
    the only lever we have to make it use the refresh token instead.
    """
    recorder = patched(
        _Recorder(failures=[_as_transport_error(AuthorizationRequired("expired")), None]),
        stored_expiry=2_000_000_000.0,
    )

    async with mcp_client.connect_upwork(None) as client:
        assert client == "client"

    assert recorder.expiries == [2_000_000_000.0, mcp_client._REFRESH_NOW]


async def test_an_already_expired_token_is_not_retried(patched):
    """A past expiry already made the SDK refresh; a second attempt replays it."""
    recorder = patched(
        _Recorder(failures=[_as_transport_error(AuthorizationRequired("expired"))]),
        stored_expiry=1.0,
    )

    with pytest.raises(BaseException):
        async with mcp_client.connect_upwork(None):
            pass

    assert recorder.expiries == [1.0]


async def test_an_unknown_expiry_is_retried(patched):
    """No `expires_in` stored means the SDK never refreshed — so the retry applies."""
    recorder = patched(
        _Recorder(failures=[_as_transport_error(AuthorizationRequired("expired")), None]),
        stored_expiry=None,
    )

    async with mcp_client.connect_upwork(None):
        pass

    assert recorder.expiries == [None, mcp_client._REFRESH_NOW]


async def test_other_failures_are_not_retried(patched):
    """Only a dead grant justifies a second connection. A 500 must fail once."""
    recorder = patched(
        _Recorder(failures=[_as_transport_error(RuntimeError("upwork is down"))]),
        stored_expiry=2_000_000_000.0,
    )

    with pytest.raises(BaseException):
        async with mcp_client.connect_upwork(None):
            pass

    assert recorder.expiries == [2_000_000_000.0]


async def test_an_interactive_run_is_not_retried(patched):
    """`agent auth` *wants* the browser flow; retrying would only delay it."""
    recorder = patched(
        _Recorder(failures=[_as_transport_error(AuthorizationRequired("expired"))]),
        stored_expiry=2_000_000_000.0,
    )

    with pytest.raises(BaseException):
        async with mcp_client.connect_upwork(None, interactive=True):
            pass

    assert recorder.expiries == [2_000_000_000.0]


# ------------------------------------------------------------ what the operator reads


async def test_both_grants_refused_says_so(patched):
    """The old message blamed expiry for what is really a rejected refresh token.

    They need different actions from the operator only in that one is worth
    reporting as a bug; but reading "expired" after re-authorizing an hour ago is
    how a real cause gets dismissed.
    """
    expired = _as_transport_error(AuthorizationRequired("expired"))
    patched(_Recorder(failures=[expired, expired]), stored_expiry=2_000_000_000.0)

    with pytest.raises(AuthorizationRequired) as caught:
        async with mcp_client.connect_upwork(None):
            pass

    assert "refresh token" in str(caught.value)
    assert "agent auth" in str(caught.value)


# ------------------------------------------------------ finding the token endpoint


class _FakeHttp:
    """An unauthenticated client that answers only the URLs it was given."""

    def __init__(self, routes: dict[str, dict]) -> None:
        self.routes = routes
        self.requested: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, request):
        url = str(request.url)
        self.requested.append(url)
        body = self.routes.get(url)
        if body is None:
            return httpx2.Response(404, request=request)
        return httpx2.Response(200, json=body, request=request)


# Trimmed from what mcp.upwork.com actually serves (checked 2026-09-10). The issuer
# is mcp.upwork.com but the token endpoint is on www.upwork.com — which is exactly
# why the SDK's `<server>/token` guess 404s.
_RESOURCE = {
    "resource": "https://mcp.upwork.com/mcp",
    "authorization_servers": ["https://mcp.upwork.com"],
}
_SERVER = {
    "issuer": "https://mcp.upwork.com",
    "authorization_endpoint": "https://www.upwork.com/ab/account-security/oauth2/authorize",
    "token_endpoint": "https://www.upwork.com/api/v3/oauth2/token",
    "response_types_supported": ["code"],
}


def _serving(monkeypatch, routes):
    fake = _FakeHttp(routes)
    monkeypatch.setattr(mcp_client, "create_mcp_http_client", lambda **kw: fake)
    return fake


async def test_discovery_finds_the_real_token_endpoint(monkeypatch):
    """The bug that made every refresh fail.

    Without this the SDK falls back to `<server>/token` — https://mcp.upwork.com/token,
    which 404s. It has never once refreshed successfully from a cold process.
    """
    _serving(
        monkeypatch,
        {
            "https://mcp.upwork.com/.well-known/oauth-protected-resource/mcp": _RESOURCE,
            "https://mcp.upwork.com/.well-known/oauth-authorization-server": _SERVER,
        },
    )

    metadata, auth_server_url = await mcp_client._discover_oauth_metadata()

    assert str(metadata.token_endpoint) == "https://www.upwork.com/api/v3/oauth2/token"
    assert auth_server_url == "https://mcp.upwork.com"


async def test_discovery_walks_the_fallback_chain(monkeypatch):
    """RFC 9728 and RFC 8414 both define ordered fallbacks; a 404 is not the end."""
    fake = _serving(
        monkeypatch,
        {
            "https://mcp.upwork.com/.well-known/oauth-protected-resource": _RESOURCE,
            "https://mcp.upwork.com/.well-known/openid-configuration": _SERVER,
        },
    )

    metadata, _ = await mcp_client._discover_oauth_metadata()

    assert metadata is not None
    # Both first choices were tried and refused before the fallbacks answered.
    assert "https://mcp.upwork.com/.well-known/oauth-protected-resource/mcp" in fake.requested
    assert "https://mcp.upwork.com/.well-known/oauth-authorization-server" in fake.requested


async def test_discovery_failing_is_not_fatal(monkeypatch):
    """Upwork being unreachable must not turn into a crash before the real request.

    The caller falls back to the SDK's own behaviour, which is where it was anyway.
    """
    _serving(monkeypatch, {})

    metadata, auth_server_url = await mcp_client._discover_oauth_metadata()

    assert metadata is None
    assert auth_server_url is None
