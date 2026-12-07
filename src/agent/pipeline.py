"""The daily run: search, prefilter, score, detail, draft, digest.

Ordering is deliberate and is where the cost control lives:

1. Search is cheap and server-side filtered, so hard excludes that Upwork can do
   (payment verification, proposal ceiling) never reach us.
2. The local prefilter is free. It runs before any token is spent.
3. Scoring is cheap per job but not free, so it runs on survivors only, batched.
4. The detail fetch is one API call per job, so it runs only above
   `fetch_detail_for_scores_above` — and it is required before drafting, because
   search returns a truncated description.
5. Drafting is the expensive step and runs on the shortlist only.

Every path writes a `runs` row. A run that fails silently is the failure mode that
lets a job agent quietly stop working for a month.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import yaml

from . import db
from .config import CONFIG_DIR, Config, load
from .errors import detail, unwrap
from .filters import prefilter
from .llm import Usage
from .notify import telegram
from .proposals import extract_requirements, write_proposal
from .scoring import score_jobs
from .upwork.mcp_client import connect_upwork
from .upwork.models import Job

log = logging.getLogger(__name__)


@dataclass
class RunStats:
    jobs_found: int = 0
    jobs_new: int = 0
    jobs_excluded: int = 0
    jobs_scored: int = 0
    proposals_generated: int = 0
    connects_estimated_total: int = 0
    exclusion_reasons: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "jobs_found": self.jobs_found,
            "jobs_new": self.jobs_new,
            "jobs_excluded": self.jobs_excluded,
            "jobs_scored": self.jobs_scored,
            "proposals_generated": self.proposals_generated,
            "connects_estimated_total": self.connects_estimated_total,
        }


def _skills() -> dict[str, Any]:
    return yaml.safe_load((CONFIG_DIR / "skills.yaml").read_text(encoding="utf-8")) or {}


# ------------------------------------------------------------------ discovery


async def discover(conn, client, cfg: Config, stats: RunStats) -> None:
    """Run every enabled search, prefilter, and persist."""
    skills = _skills()
    cap = cfg.settings.run.daily_job_cap
    seen: set[str] = set()

    # Jobs the operator already applied to on Upwork. They are excluded here rather
    # than at digest time so they never consume a scoring token.
    already_applied = await client.submitted_job_ids()
    if already_applied:
        log.info("%d jobs already applied to; excluding", len(already_applied))

    for search in cfg.searches.enabled():
        if stats.jobs_found >= cap:
            log.info("daily_job_cap %d reached; skipping remaining searches", cap)
            break

        params = search.params(cfg.searches.defaults)
        try:
            jobs = await client.search_all(
                params,
                max_pages=search.max_pages or cfg.searches.defaults.max_pages,
                source_search=search.name,
            )
        except Exception as exc:
            # One dead search must not kill the run — the others still have value.
            log.exception("search %r failed: %s", search.name, unwrap(exc))
            continue

        log.info("search %-20s -> %d jobs", search.name, len(jobs))

        for job in jobs:
            if job.upwork_job_id in seen or stats.jobs_found >= cap:
                continue
            seen.add(job.upwork_job_id)
            stats.jobs_found += 1

            job_id, is_new = await db.upsert_job(conn, job.to_row())
            if is_new:
                stats.jobs_new += 1

            reason: str | None = None
            if job.upwork_job_id in already_applied:
                reason = "already_applied"
            else:
                reason = prefilter(job, cfg.preferences, skills)

            if reason:
                stats.jobs_excluded += 1
                stats.exclusion_reasons[reason] = stats.exclusion_reasons.get(reason, 0) + 1
                await db.mark_excluded(conn, job_id, reason)

    log.info(
        "discovery: %d found, %d new, %d excluded (%s)",
        stats.jobs_found,
        stats.jobs_new,
        stats.jobs_excluded,
        ", ".join(f"{k}={v}" for k, v in sorted(stats.exclusion_reasons.items())) or "none",
    )


# -------------------------------------------------------------------- scoring


async def score_pending(conn, cfg: Config, usage: Usage, stats: RunStats) -> None:
    rows = await db.jobs_needing_score(conn, cfg.settings.rubric_version)
    if not rows:
        log.info("nothing to score")
        return

    jobs = [_job_from_row(r) for r in rows]
    scores = await score_jobs(jobs, cfg, usage)

    for row, job in zip(rows, jobs):
        if (result := scores.get(job.upwork_job_id)) is None:
            continue
        await db.save_score(
            conn,
            job_id=row["id"],
            score=result.score,
            reasoning=result.reasoning,
            model=cfg.settings.models.scoring,
            rubric_version=cfg.settings.rubric_version,
        )
        stats.jobs_scored += 1


# ------------------------------------------------------------------- drafting


async def draft_shortlist(
    conn, client, cfg: Config, usage: Usage, stats: RunStats, *, dry_run: bool
) -> list[telegram.DigestEntry]:
    rows = await db.shortlist(
        conn,
        rubric_version=cfg.settings.rubric_version,
        threshold=cfg.settings.run.score_threshold,
        limit=cfg.settings.run.max_proposals_per_day,
    )
    log.info("shortlist: %d jobs at or above score %d", len(rows), cfg.settings.run.score_threshold)

    entries: list[telegram.DigestEntry] = []
    for row in rows:
        job = _job_from_row(row)

        # Search only gives a truncated snippet. Writing a proposal from it would
        # mean pitching against half a brief, so detail is mandatory here even
        # though it costs a call.
        connects: int | None = None
        try:
            job, status = await client.job_detail(job)
            connects = status.cost_for_job
            if status.balance is not None:
                log.info("connects balance: %d (this job costs %s)", status.balance, connects)
        except Exception as exc:
            log.warning(
                "detail fetch failed for %s (%s); skipping",
                job.upwork_job_id,
                unwrap(exc),
            )
            continue

        if job.can_apply is False:
            await db.mark_excluded(conn, row["id"], "closed_or_ineligible")
            continue

        if requirements := extract_requirements(job):
            await conn.execute(
                "UPDATE jobs SET proposal_requirements = %s, detail_fetched = true WHERE id = %s",
                (requirements, row["id"]),
            )

        draft, summary = await write_proposal(job, cfg, usage)
        if draft is None:
            continue

        proposal_id: int | None = None
        if not dry_run:
            proposal_id = await db.save_proposal(
                conn,
                job_id=row["id"],
                draft_text=draft.text,
                model=cfg.settings.models.proposal,
                profile_summary=summary,
                connects_estimated=connects,
                bid_amount=draft.bid_amount,
            )
        stats.proposals_generated += 1
        stats.connects_estimated_total += connects or 0

        entries.append(
            telegram.DigestEntry(
                title=job.title,
                url=job.url,
                score=row["score"],
                reasoning=row.get("reasoning"),
                budget=job.budget_display,
                client_country=job.client.country,
                proposal_text=draft.text,
                connects_estimated=connects,
                bid_amount=draft.bid_amount,
                job_type=job.job_type,
                proposal_id=proposal_id,
            )
        )

    return entries


# ------------------------------------------------------------------- the run


async def daily(*, dry_run: bool = False) -> RunStats:
    cfg = load()
    usage = Usage()
    stats = RunStats()

    async with db.connect() as conn:
        run_id = await db.start_run(conn, dry_run=dry_run)
        try:
            async with connect_upwork(conn) as client:
                await discover(conn, client, cfg, stats)
                await score_pending(conn, cfg, usage, stats)
                entries = await draft_shortlist(
                    conn, client, cfg, usage, stats, dry_run=dry_run
                )

            await telegram.send_digest(
                entries, stats=stats.as_dict(), dry_run=dry_run
            )
            await db.finish_run(
                conn,
                run_id,
                status="ok",
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=round(usage.cost_usd, 4),
                **stats.as_dict(),
            )
        except Exception as exc:
            await db.finish_run(
                conn,
                run_id,
                status="error",
                error=detail(exc),
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=round(usage.cost_usd, 4),
                **stats.as_dict(),
            )
            # The operator has to know the morning digest is not coming.
            await telegram.send_error(f"Daily run failed: {unwrap(exc)}")
            raise

    log.info(
        "run complete: %d drafted, $%.3f in tokens, ~%d connects to apply to all",
        stats.proposals_generated,
        usage.cost_usd,
        stats.connects_estimated_total,
    )
    return stats


# -------------------------------------------------------------------- helpers


def _job_from_row(row: dict[str, Any]) -> Job:
    """Rebuild a Job from a database row.

    `raw` holds the original payload, so search-shaped jobs round-trip exactly. The
    column values are the fallback for rows written before a schema change.
    """
    raw = row.get("raw") or {}
    if raw.get("id"):
        job = Job.from_search(raw, source_search=row.get("source_search"))
        if detail := raw.get("detail"):
            job = job.merge_detail(detail)
        return job

    return Job(
        upwork_job_id=row["upwork_job_id"],
        title=row["title"],
        description=row.get("description") or "",
        url=row.get("url"),
        job_type=row.get("job_type"),
        experience_level=row.get("experience_level"),
        duration=row.get("duration"),
        budget_min=row.get("budget_min"),
        budget_max=row.get("budget_max"),
        hourly_min=row.get("hourly_min"),
        hourly_max=row.get("hourly_max"),
        skills=row.get("skills") or [],
        proposal_count=row.get("proposal_count"),
        posted_at=row.get("posted_at"),
        source_search=row.get("source_search"),
    )
