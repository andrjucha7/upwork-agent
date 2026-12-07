"""The access-token expiry the MCP SDK forgets across process restarts.

The SDK keeps `token_expiry_time` in memory only: `_initialize()` reloads the tokens
from storage but not the expiry, and `is_token_valid()` reads an unset expiry as
valid. A fresh process therefore presented a long-dead access token, took a 401, and
went to the full browser flow — which on cron is "authorization has expired", with a
perfectly good refresh token unused in the database. These tests cover the value
`connect_upwork` primes the provider with to close that hole.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from agent.db import PostgresTokenStorage

SERVER = "https://mcp.upwork.com/mcp"


class _FakeCursor:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    async def execute(self, *args: Any) -> None:
        pass

    async def fetchone(self) -> dict[str, Any] | None:
        return self._row

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass


class _FakeConn:
    """Just enough psycopg to serve `SELECT * FROM mcp_tokens WHERE id = 1`."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row
        self.executed: list[tuple[Any, ...]] = []

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._row)

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.executed.append((sql, params))


def _row(**overrides: Any) -> dict[str, Any]:
    obtained = datetime(2026, 9, 6, 5, 0, tzinfo=timezone.utc)
    row = {
        "id": 1,
        "server_url": SERVER,
        "tokens": {"access_token": "at", "refresh_token": "rt", "expires_in": 3600},
        "client_info": None,
        "tokens_obtained_at": obtained,
        "updated_at": obtained,
    }
    row.update(overrides)
    return row


def _storage(row: dict[str, Any] | None) -> tuple[PostgresTokenStorage, _FakeConn]:
    conn = _FakeConn(row)
    return PostgresTokenStorage(conn, SERVER), conn  # type: ignore[arg-type]


async def test_expiry_is_issue_time_plus_lifetime_less_the_skew():
    storage, _ = _storage(_row())
    obtained = datetime(2026, 9, 6, 5, 0, tzinfo=timezone.utc).timestamp()
    assert await storage.access_token_expiry(skew=60) == obtained + 3600 - 60


async def test_a_token_stored_yesterday_reads_as_expired():
    """The whole point: yesterday's access token must not look valid today."""
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    storage, _ = _storage(_row(tokens_obtained_at=yesterday, updated_at=yesterday))
    expiry = await storage.access_token_expiry()
    assert expiry is not None
    assert expiry < datetime.now(timezone.utc).timestamp()


async def test_a_token_stored_moments_ago_reads_as_valid():
    now = datetime.now(timezone.utc)
    storage, _ = _storage(_row(tokens_obtained_at=now, updated_at=now))
    expiry = await storage.access_token_expiry()
    assert expiry is not None
    assert expiry > datetime.now(timezone.utc).timestamp()


async def test_rows_written_before_migration_003_fall_back_to_updated_at():
    updated = datetime(2026, 9, 6, 5, 0, tzinfo=timezone.utc)
    storage, _ = _storage(_row(tokens_obtained_at=None, updated_at=updated))
    assert await storage.access_token_expiry(skew=0) == updated.timestamp() + 3600


@pytest.mark.parametrize(
    "row",
    [
        None,
        _row(tokens=None),
        _row(tokens={"access_token": "at"}),  # server sent no expires_in
        _row(tokens={"access_token": "at", "expires_in": "not-a-number"}),
    ],
    ids=["no row", "no tokens", "no expires_in", "unparseable expires_in"],
)
async def test_unknown_expiry_is_none_rather_than_a_guess(row):
    """None restores the old behaviour for that request: try it, let the 401 decide."""
    storage, _ = _storage(row)
    assert await storage.access_token_expiry() is None


async def test_a_token_for_another_server_is_not_ours():
    storage, _ = _storage(_row(server_url="https://mcp.example.com/mcp"))
    assert await storage.access_token_expiry() is None


async def test_set_tokens_stamps_the_issue_time_in_the_same_statement():
    """Two statements would let a crash pair a new token with an old issue time."""
    from mcp.shared.auth import OAuthToken

    storage, conn = _storage(_row())
    await storage.set_tokens(OAuthToken(access_token="new", expires_in=3600))

    assert len(conn.executed) == 1
    sql, _params = conn.executed[0]
    assert "tokens_obtained_at" in sql and "tokens" in sql
