"""OAuth 2.1 + dynamic client registration against mcp.upwork.com.

Upwork's MCP server issues no API keys. The first run opens a browser flow; after
that the refresh token in `mcp_tokens` carries the agent, so the VPS never needs a
browser again.

Written against MCP SDK 2.0, whose surface differs from the 1.x examples still in
circulation: the transport is `streamable_http_client`, and `OAuthClientProvider`
is an httpx2 auth flow handed to the client rather than to the transport.
"""

from __future__ import annotations

import asyncio
import logging
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlparse

from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

from ..config import UPWORK_MCP_URL

log = logging.getLogger(__name__)

_CALLBACK_PATH = "/callback"


class AuthorizationRequired(RuntimeError):
    """The SDK wants to start a full browser flow and nobody is watching.

    Raised from `redirect_handler`, which the SDK reaches for two different
    reasons: there is no usable grant at all, or an access token 401'd. Only the
    first genuinely needs the operator. `connect_upwork` catches this to tell them
    apart, so it is a named type rather than a bare `RuntimeError` — and it is
    caught with `errors.find`, since by the time it leaves the transport it is
    wrapped in an `ExceptionGroup`.
    """

_SUCCESS_PAGE = b"""<!doctype html><meta charset=utf-8>
<title>Upwork agent connected</title>
<body style="font-family:system-ui;padding:3rem;max-width:32rem">
<h2>Connected.</h2>
<p>The agent now holds an Upwork token. You can close this tab and return to your
terminal.</p>
"""


def client_metadata(redirect_uri: str) -> OAuthClientMetadata:
    return OAuthClientMetadata(
        client_name="upwork-agent (personal job digest)",
        redirect_uris=[redirect_uri],  # type: ignore[list-item]
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",  # public client, PKCE only
        application_type="native",
    )


class _CallbackServer:
    """A one-shot loopback listener for the authorization code.

    Loopback redirect is the only option here: the agent is a native client with no
    hosted redirect URI, and on the VPS the operator reaches it through an SSH
    tunnel (see docs/deploy-vps.md).
    """

    def __init__(self, port: int, bind: str = "127.0.0.1") -> None:
        self.port = port
        self.bind = bind
        self._result: tuple[str, str | None] | None = None
        self._done = asyncio.Event()
        self._loop = asyncio.get_event_loop()
        self._server: HTTPServer | None = None

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 — stdlib naming
                parsed = urlparse(self.path)
                if parsed.path != _CALLBACK_PATH:
                    self.send_response(404)
                    self.end_headers()
                    return
                params = parse_qs(parsed.query)
                if "error" in params:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(params["error"][0].encode())
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(_SUCCESS_PAGE)
                    outer._result = (
                        params.get("code", [""])[0],
                        params.get("state", [None])[0],
                    )
                outer._loop.call_soon_threadsafe(outer._done.set)

            def log_message(self, *args: object) -> None:
                pass  # the stdlib handler logs to stderr; we have our own logger

        return Handler

    def __enter__(self) -> _CallbackServer:
        self._server = HTTPServer((self.bind, self.port), self._handler())
        Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server:
            self._server.shutdown()

    async def wait(self, timeout: float = 300) -> tuple[str, str | None]:
        async with asyncio.timeout(timeout):
            await self._done.wait()
        if self._result is None:
            raise RuntimeError("authorization failed; no code returned")
        return self._result


def build_provider(
    storage, *, port: int, interactive: bool, bind: str = "127.0.0.1"
) -> OAuthClientProvider:
    """Construct the OAuth provider.

    `interactive` decides what happens when no valid token exists. During a cron run
    it must fail loudly rather than block forever waiting on a browser that nobody
    is watching.
    """
    redirect_uri = f"http://127.0.0.1:{port}{_CALLBACK_PATH}"

    async def redirect_handler(url: str) -> None:
        if not interactive:
            raise AuthorizationRequired(
                "Upwork MCP authorization has expired and this is a non-interactive "
                "run. Re-authorize with `agent auth` (see docs/deploy-vps.md for "
                "the SSH tunnel), then the cron job will resume."
            )
        print(f"\nAuthorize the agent against Upwork:\n\n  {url}\n")
        # Opening a browser is best-effort — headless VPS has none, and the operator
        # is reading the printed URL through an SSH tunnel anyway.
        try:
            webbrowser.open(url)
        except Exception:
            pass

    async def callback_handler() -> AuthorizationCodeResult:
        with _CallbackServer(port, bind) as server:
            code, state = await server.wait()
        return AuthorizationCodeResult(code=code, state=state)

    return OAuthClientProvider(
        server_url=UPWORK_MCP_URL,
        client_metadata=client_metadata(redirect_uri),
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )
