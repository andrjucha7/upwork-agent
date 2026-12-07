"""Postgres access. Direct psycopg, not PostgREST — this is a batch job.

One connection per run is plenty: the pipeline is sequential and IO-bound on the
Anthropic and Upwork APIs, not on the database. No pool, and therefore no
psycopg_pool dependency.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .config import MIGRATIONS_DIR, load

log = logging.getLogger(__name__)


@asynccontextmanager
async def connect() -> AsyncIterator[psycopg.AsyncConnection]:
    """Open a connection for the duration of a run."""
    cfg = load()
    async with await psycopg.AsyncConnection.connect(
        cfg.env.database_url, row_factory=dict_row, autocommit=True
    ) as conn:
        yield conn


# ------------------------------------------------------------------ migrations


async def migrate(conn: psycopg.AsyncConnection) -> list[str]:
    """Apply every unapplied migration in order. Returns the versions applied.

    Each file runs inside its own transaction, so a failure half-way through a
    migration leaves no partial schema behind.
    """
    # schema_migrations is created by 001, so it may not exist on a fresh database.
    async with conn.cursor() as cur:
        await cur.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version text PRIMARY KEY,"
            " applied_at timestamptz NOT NULL DEFAULT now())"
        )
        await cur.execute("SELECT version FROM schema_migrations")
        done = {r["version"] for r in await cur.fetchall()}

    # glob() on a missing directory yields nothing, which would report "none pending"
    # on a database with no schema at all — a silent failure, and the exact shape of
    # one that is hard to spot because it looks like a successful no-op run.
    files = sorted(MIGRATIONS_DIR.glob("*.sql")) if MIGRATIONS_DIR.is_dir() else []
    if not files:
        raise RuntimeError(
            f"no migrations found in {MIGRATIONS_DIR} "
            f"(directory {'exists' if MIGRATIONS_DIR.is_dir() else 'does not exist'}). "
            "Set AGENT_ROOT if the package is installed outside the repo."
        )

    applied: list[str] = []
    for path in files:
        version = path.stem
        if version in done:
            continue
        log.info("applying migration %s", version)
        sql = path.read_text(encoding="utf-8")
        async with conn.transaction():
            await conn.execute(sql)  # type: ignore[arg-type]
            await conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
            )
        applied.append(version)
    return applied


# ------------------------------------------------------------------------ jobs

_JOB_COLUMNS = (
    "upwork_job_id",
    "title",
    "description",
    "url",
    "job_type",
    "experience_level",
    "duration",
    "workload",
    "budget_min",
    "budget_max",
    "hourly_min",
    "hourly_max",
    "skills",
    "proposal_count",
    "proposal_requirements",
    "posted_at",
    "client_country",
    "client_timezone",
    "client_total_spent",
    "client_hires",
    "client_rating",
    "client_payment_verified",
    "client_member_since",
    "source_search",
    "raw",
)


async def upsert_job(conn: psycopg.AsyncConnection, job: dict[str, Any]) -> tuple[int, bool]:
    """Insert or refresh a job by its Upwork id. Returns (row id, is_new).

    Re-seeing a job updates the volatile fields (proposal_count especially) and
    bumps last_seen_at, but never resets excluded_reason or detail_fetched — those
    are decisions the pipeline already made and paid for.
    """
    values = [job.get(c) for c in _JOB_COLUMNS]
    # raw is jsonb; psycopg needs it as a json string, not a dict.
    values[_JOB_COLUMNS.index("raw")] = json.dumps(job.get("raw") or {})

    placeholders = ", ".join(["%s"] * len(_JOB_COLUMNS))
    updatable = ("title", "description", "proposal_count", "raw")
    set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in updatable)

    async with conn.cursor() as cur:
        await cur.execute(
            f"INSERT INTO jobs ({', '.join(_JOB_COLUMNS)}) VALUES ({placeholders}) "
            f"ON CONFLICT (upwork_job_id) DO UPDATE SET {set_clause}, last_seen_at = now() "
            f"RETURNING id, (xmax = 0) AS inserted",
            values,
        )
        row = await cur.fetchone()
    assert row is not None
    return row["id"], row["inserted"]


async def mark_excluded(conn: psycopg.AsyncConnection, job_id: int, reason: str) -> None:
    await conn.execute(
        "UPDATE jobs SET excluded_reason = %s WHERE id = %s", (reason, job_id)
    )


async def jobs_needing_score(
    conn: psycopg.AsyncConnection, rubric_version: int
) -> list[dict[str, Any]]:
    """Jobs that passed the prefilter and have no score under the current rubric."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT j.* FROM jobs j "
            "LEFT JOIN job_scores s ON s.job_id = j.id AND s.rubric_version = %s "
            "WHERE j.excluded_reason IS NULL AND s.id IS NULL "
            "ORDER BY j.posted_at DESC NULLS LAST",
            (rubric_version,),
        )
        return await cur.fetchall()


# ---------------------------------------------------------------------- scores


async def save_score(
    conn: psycopg.AsyncConnection,
    *,
    job_id: int,
    score: int,
    reasoning: str | None,
    model: str,
    rubric_version: int,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO job_scores"
        " (job_id, score, reasoning, model, rubric_version, input_tokens, output_tokens)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (job_id, rubric_version) DO UPDATE SET"
        "  score = EXCLUDED.score, reasoning = EXCLUDED.reasoning,"
        "  model = EXCLUDED.model, scored_at = now()",
        (job_id, score, reasoning, model, rubric_version, input_tokens, output_tokens),
    )


async def shortlist(
    conn: psycopg.AsyncConnection, *, rubric_version: int, threshold: int, limit: int
) -> list[dict[str, Any]]:
    """Scored jobs above the threshold that have no proposal drafted yet.

    Ordered by score, then recency — the tie-break that decides who gets one of the
    day's limited proposal slots.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT j.*, s.score, s.reasoning FROM jobs j "
            "JOIN job_scores s ON s.job_id = j.id AND s.rubric_version = %s "
            "LEFT JOIN proposals p ON p.job_id = j.id "
            "WHERE j.excluded_reason IS NULL AND s.score >= %s AND p.id IS NULL "
            "ORDER BY s.score DESC, j.posted_at DESC NULLS LAST "
            "LIMIT %s",
            (rubric_version, threshold, limit),
        )
        return await cur.fetchall()


# ------------------------------------------------------------------- proposals


async def save_proposal(
    conn: psycopg.AsyncConnection,
    *,
    job_id: int,
    draft_text: str,
    model: str,
    profile_summary: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    connects_estimated: int | None = None,
    bid_amount: float | None = None,
) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO proposals"
            " (job_id, draft_text, model, profile_summary, input_tokens, output_tokens,"
            "  connects_estimated, bid_amount)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (job_id) DO UPDATE SET"
            "  draft_text = EXCLUDED.draft_text, model = EXCLUDED.model,"
            "  profile_summary = EXCLUDED.profile_summary, generated_at = now(),"
            "  bid_amount = EXCLUDED.bid_amount,"
            # A regenerated draft supersedes any hand-edited text and any earlier
            # failure: keeping either would let the operator approve one thing and
            # send another.
            "  edited_text = NULL, submit_error = NULL"
            " RETURNING id",
            (
                job_id,
                draft_text,
                model,
                profile_summary,
                input_tokens,
                output_tokens,
                connects_estimated,
                bid_amount,
            ),
        )
        row = await cur.fetchone()
    assert row is not None
    return row["id"]


async def set_proposal_status(
    conn: psycopg.AsyncConnection, proposal_id: int, status: str
) -> bool:
    """Update a draft's status from the Telegram bot. Returns False if unknown id."""
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE proposals SET status = %s,"
            " sent_at = CASE WHEN %s = 'sent' THEN now() ELSE sent_at END"
            " WHERE id = %s RETURNING id",
            (status, status, proposal_id),
        )
        return await cur.fetchone() is not None


async def set_proposal_bid(
    conn: psycopg.AsyncConnection, proposal_id: int, bid_amount: float
) -> bool:
    """Change the bid without touching the letter."""
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE proposals SET bid_amount = %s WHERE id = %s RETURNING id",
            (bid_amount, proposal_id),
        )
        return await cur.fetchone() is not None


async def set_proposal_text(
    conn: psycopg.AsyncConnection, proposal_id: int, text: str
) -> bool:
    """Store a letter the operator wrote themselves.

    Goes to `edited_text`, not `draft_text`, so the model's original stays visible
    for comparison. `submission_text` is what actually gets sent.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE proposals SET edited_text = %s, submit_error = NULL"
            " WHERE id = %s RETURNING id",
            (text, proposal_id),
        )
        return await cur.fetchone() is not None


async def record_submission(
    conn: psycopg.AsyncConnection,
    proposal_id: int,
    *,
    upwork_proposal_id: str | None,
    connects_spent: int | None,
) -> None:
    """Mark a proposal as actually submitted to Upwork."""
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE proposals SET status = 'sent', submitted_at = now(),"
            " sent_at = now(), upwork_proposal_id = %s, connects_spent = %s,"
            " submit_error = NULL"
            " WHERE id = %s",
            (upwork_proposal_id, connects_spent, proposal_id),
        )


async def record_submit_failure(
    conn: psycopg.AsyncConnection, proposal_id: int, error: str
) -> None:
    """Record why a submission did not happen, leaving the draft actionable.

    Status deliberately stays 'draft': the operator fixes the cause — adds Connects,
    answers the screening questions — and taps Accept again on the same draft.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE proposals SET submit_error = %s WHERE id = %s",
            (error[:2000], proposal_id),
        )


async def submissions_today(conn: psycopg.AsyncConnection) -> tuple[int, int]:
    """(count, connects spent) submitted since local midnight, for the daily caps."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT count(*) AS n, coalesce(sum(connects_spent), 0) AS connects"
            " FROM proposals"
            " WHERE submitted_at >= date_trunc('day', now())"
        )
        row = await cur.fetchone()
    return (row["n"], row["connects"]) if row else (0, 0)


def submission_text(row: dict[str, Any]) -> str:
    """What would actually be sent for this proposal.

    A hand-written replacement always wins over the model's draft. One function so
    the digest, the Telegram preview and the submission can never disagree about
    which text the operator approved.
    """
    return row.get("edited_text") or row["draft_text"]


async def get_proposal(
    conn: psycopg.AsyncConnection, proposal_id: int
) -> dict[str, Any] | None:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT p.*, j.title, j.description, j.url, j.upwork_job_id, j.job_type "
            "FROM proposals p JOIN jobs j ON j.id = p.job_id WHERE p.id = %s",
            (proposal_id,),
        )
        return await cur.fetchone()


# ------------------------------------------------------------------------ runs


async def start_run(conn: psycopg.AsyncConnection, *, dry_run: bool) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO runs (dry_run) VALUES (%s) RETURNING id", (dry_run,)
        )
        row = await cur.fetchone()
    assert row is not None
    return row["id"]


async def finish_run(
    conn: psycopg.AsyncConnection,
    run_id: int,
    *,
    status: str,
    error: str | None = None,
    **counters: Any,
) -> None:
    """Close out a run row. Called on every path, including failure.

    A run that ends without a row here is a bug — silent failures are how a
    scraper quietly stops working for three weeks.
    """
    allowed = {
        "jobs_found",
        "jobs_new",
        "jobs_excluded",
        "jobs_scored",
        "proposals_generated",
        "input_tokens",
        "output_tokens",
        "cost_usd",
    }
    fields = {k: v for k, v in counters.items() if k in allowed}
    sets = ", ".join(f"{k} = %s" for k in fields)
    sets = f"{sets}, " if sets else ""
    await conn.execute(
        f"UPDATE runs SET {sets}status = %s, error = %s, finished_at = now() WHERE id = %s",
        (*fields.values(), status, error, run_id),
    )


async def last_run(conn: psycopg.AsyncConnection) -> dict[str, Any] | None:
    async with conn.cursor() as cur:
        await cur.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1")
        return await cur.fetchone()


# ------------------------------------------------------------------ mcp tokens


class PostgresTokenStorage:
    """MCP `TokenStorage` backed by the mcp_tokens table.

    Tokens live in Postgres rather than on disk so a redeployed container does not
    force the operator through the browser OAuth flow again. The table has RLS on
    with no policies, so only the agent's direct Postgres role can read it.

    It also records *when* the tokens were written, which the `TokenStorage`
    protocol does not ask for. The SDK holds an access token's expiry in memory
    only — a reloaded token comes back with `token_expiry_time` unset, which
    `is_token_valid()` reads as "valid forever" — so a fresh process presents an
    expired access token, takes a 401, and jumps to the full browser flow without
    ever spending the refresh token. `expires_in` is a duration, so reconstructing
    the expiry needs the issue time; `access_token_expiry` is what
    `connect_upwork` primes the provider with. See migration 003.
    """

    def __init__(self, conn: psycopg.AsyncConnection, server_url: str) -> None:
        self._conn = conn
        self._server_url = server_url

    async def _row(self) -> dict[str, Any] | None:
        async with self._conn.cursor() as cur:
            await cur.execute("SELECT * FROM mcp_tokens WHERE id = 1")
            row = await cur.fetchone()
        # A token issued for a different server URL is not ours to use.
        if row and row["server_url"] != self._server_url:
            return None
        return row

    async def _write(self, column: str, value: Any) -> None:
        await self._conn.execute(
            f"INSERT INTO mcp_tokens (id, server_url, {column}) VALUES (1, %s, %s) "
            f"ON CONFLICT (id) DO UPDATE SET server_url = EXCLUDED.server_url, "
            f"{column} = EXCLUDED.{column}, updated_at = now()",
            (self._server_url, json.dumps(value)),
        )

    async def get_tokens(self):  # -> OAuthToken | None
        from mcp.shared.auth import OAuthToken

        row = await self._row()
        if not row or not row["tokens"]:
            return None
        return OAuthToken.model_validate(row["tokens"])

    async def set_tokens(self, tokens) -> None:
        # Not `_write`: the issue time has to land in the same statement as the
        # token it describes, or a crash between the two leaves an expiry that
        # belongs to the previous token.
        await self._conn.execute(
            "INSERT INTO mcp_tokens (id, server_url, tokens, tokens_obtained_at) "
            "VALUES (1, %s, %s, now()) "
            "ON CONFLICT (id) DO UPDATE SET server_url = EXCLUDED.server_url, "
            "tokens = EXCLUDED.tokens, "
            "tokens_obtained_at = EXCLUDED.tokens_obtained_at, updated_at = now()",
            (self._server_url, json.dumps(tokens.model_dump(mode="json", exclude_none=True))),
        )

    async def access_token_expiry(self, *, skew: float = 60.0) -> float | None:
        """Unix time the stored access token stops being usable, or None.

        `skew` is subtracted so a token with seconds left is refreshed now rather
        than expiring mid-run — the pipeline holds one session open across several
        minutes of drafting.

        Falls back to `updated_at` for rows written before migration 003; on any row
        this agent wrote, that is within seconds of the token itself.
        """
        row = await self._row()
        if not row or not row["tokens"]:
            return None
        expires_in = row["tokens"].get("expires_in")
        obtained_at = row.get("tokens_obtained_at") or row["updated_at"]
        if expires_in is None or obtained_at is None:
            return None  # the server did not say; let the 401 path handle it
        try:
            return obtained_at.timestamp() + int(expires_in) - skew
        except (TypeError, ValueError):
            log.warning("mcp_tokens.expires_in is not a number: %r", expires_in)
            return None

    async def get_client_info(self):  # -> OAuthClientInformationFull | None
        from mcp.shared.auth import OAuthClientInformationFull

        row = await self._row()
        if not row or not row["client_info"]:
            return None
        return OAuthClientInformationFull.model_validate(row["client_info"])

    async def set_client_info(self, client_info) -> None:
        await self._write(
            "client_info", client_info.model_dump(mode="json", exclude_none=True)
        )
