"""CLI entry point. `agent <command>`.

Commands:
  migrate   apply pending SQL migrations
  auth      one-time interactive Upwork OAuth (see docs/deploy-vps.md)
  discover  search and prefilter only — no model calls, no cost
  daily     the full run; this is what cron invokes
  bot       long-polling Telegram daemon
  doctor    check config, database, and Upwork connectivity
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from . import db
from .config import load
from .errors import unwrap


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-22s %(message)s",
        datefmt="%H:%M:%S",
    )
    # httpx logs every request at INFO, which drowns the run log.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)


# ------------------------------------------------------------------ commands


async def cmd_migrate() -> int:
    async with db.connect() as conn:
        applied = await db.migrate(conn)
    print(f"applied {len(applied)} migration(s): {', '.join(applied) or 'none pending'}")
    return 0


async def cmd_auth() -> int:
    from .upwork.mcp_client import connect_upwork

    async with db.connect() as conn:
        # interactive=True lets the OAuth flow open a browser instead of failing.
        async with connect_upwork(conn, interactive=True) as client:
            profile = await client.profile()
    name = str(profile).replace("\n", " ")[:120]
    print(f"Authorized. Tokens stored in mcp_tokens.\nProfile check: {name}")
    return 0


async def cmd_discover() -> int:
    """Search and prefilter without spending a token. The cheap smoke test."""
    from .pipeline import RunStats, discover
    from .upwork.mcp_client import connect_upwork

    cfg = load()
    stats = RunStats()
    async with db.connect() as conn:
        run_id = await db.start_run(conn, dry_run=True)
        async with connect_upwork(conn) as client:
            await discover(conn, client, cfg, stats)
        await db.finish_run(conn, run_id, status="ok", **stats.as_dict())

    print(
        f"{stats.jobs_found} found, {stats.jobs_new} new, {stats.jobs_excluded} excluded"
    )
    for reason, count in sorted(stats.exclusion_reasons.items(), key=lambda kv: -kv[1]):
        print(f"  {count:3d}  {reason}")
    return 0


async def cmd_daily(dry_run: bool) -> int:
    from .pipeline import daily

    stats = await daily(dry_run=dry_run)
    print(
        f"{stats.jobs_found} found, {stats.jobs_scored} scored, "
        f"{stats.proposals_generated} drafted, "
        f"~{stats.connects_estimated_total} connects to send them all"
    )
    return 0


async def cmd_bot() -> int:
    from .notify.bot import poll

    try:
        await poll()
    except KeyboardInterrupt:
        pass
    return 0


async def cmd_doctor() -> int:
    """Check every dependency before cron does it unattended at 06:45."""
    from .upwork.mcp_client import connect_upwork
    from .upwork.tools import READ_ONLY_TOOLS

    ok = True
    cfg = load()
    print(f"config      ok — {len(cfg.searches.enabled())} searches, "
          f"cap {cfg.settings.run.daily_job_cap}, threshold {cfg.settings.run.score_threshold}")
    print(f"allowlist   ok — {len(READ_ONLY_TOOLS)} read-only Upwork tools")

    try:
        async with db.connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs")
                jobs = (await cur.fetchone())["n"]
            print(f"database    ok — {jobs} jobs stored")

            try:
                async with connect_upwork(conn) as client:
                    await client.profile()
                print("upwork      ok — authorized")
            except Exception as exc:
                ok = False
                print(f"upwork      FAIL — {unwrap(exc)}\n            run `agent auth`")
    except Exception as exc:
        ok = False
        print(f"database    FAIL — {unwrap(exc)}")

    if cfg.env.telegram_bot_token and cfg.env.telegram_chat_id:
        print("telegram    ok — configured")
    else:
        print("telegram    off — TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID unset; no digest")

    return 0 if ok else 1


# ---------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("migrate", "auth", "discover", "bot", "doctor"):
        sub.add_parser(name)
    daily_parser = sub.add_parser("daily")
    daily_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run everything but persist no proposals and send no Telegram message",
    )

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    runners = {
        "migrate": cmd_migrate,
        "auth": cmd_auth,
        "discover": cmd_discover,
        "bot": cmd_bot,
        "doctor": cmd_doctor,
        "daily": lambda: cmd_daily(args.dry_run),
    }

    try:
        return asyncio.run(runners[args.command]())
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        logging.getLogger("agent").error("%s failed: %s", args.command, unwrap(exc))
        logging.getLogger("agent").debug("traceback", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
