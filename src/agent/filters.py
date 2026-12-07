"""The cheap, deterministic tier that runs before any LLM call.

Two tiers, matching the comment at the top of `config/preferences.yaml`:

- `prefilter` implements `hard_excludes` — jobs that fail these never reach the
  scorer, so a wrong call here either wastes a Haiku call on junk (false negative)
  or silently throws away a job the operator would have taken (false positive).
  Prefer false negatives: when a signal is genuinely ambiguous (unspecified
  budget, a brand-new client with no spend yet), let the job through and leave
  the judgment to `soft_penalties` and the scorer.
- `soft_penalties` implements `soft_penalties` — these never exclude anything;
  they are handed to the scorer as extra context so the model can weigh them
  against everything else it knows about the job.

Neither function calls the Anthropic API or touches the database. Both are pure
functions of a `Job`, `Preferences`, and (for skills) the parsed `skills.yaml`
dict, so they're trivial to unit test and safe to call from a hot loop.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

from agent.config import Preferences
from agent.upwork.models import Job

log = logging.getLogger(__name__)

# --------------------------------------------------------------------- matching
#
# A naive `term in haystack` check makes "crypto" match "cryptography" and "art"
# match "start". Every term below is matched with \b word boundaries instead, so
# multi-word phrases ("web design") and hyphenated ones ("on-site") still match
# correctly — \b fires on the transition between a word character and a
# non-word one, and both spaces and hyphens count as non-word characters.


def _term_pattern(term: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(term.lower())}\b")


def _contains_any(haystack: str, terms: list[str]) -> str | None:
    """Return the first term found in haystack, or None."""
    haystack = haystack.lower()
    for term in terms:
        if _term_pattern(term).search(haystack):
            return term
    return None


def _expand_slash_terms(raw_terms: list[Any]) -> list[str]:
    """skills.yaml writes alternatives as "legal / law" — split into ["legal", "law"].

    A literal-phrase match on "legal / law" would only ever fire on a posting
    that typed the slash itself, which defeats the point of listing alternatives.
    Terms without a slash ("regulated fintech", "trading bots") are kept as
    whole phrases on purpose — the words together narrow the match, and
    splitting "regulated fintech" would start excluding all fintech work.
    """
    out: list[str] = []
    for term in raw_terms:
        term = str(term).strip()
        if "/" in term:
            out.extend(part.strip() for part in term.split("/") if part.strip())
        else:
            out.append(term)
    return out


# ---------------------------------------------------------------- client shape


def _is_new_client(job: Job) -> bool:
    """No lifetime spend recorded yet — either the field is missing or genuinely zero.

    Distinct from `below_client_min_spend`: that hard-excludes an *established*
    client who has spent under the floor. A client who has spent nothing at all
    hasn't had the chance to prove anything either way, and preferences.yaml is
    explicit that this case is `new_account_policy: penalize`, not exclude.
    """
    return job.client.total_spent is None or job.client.total_spent == 0


# ------------------------------------------------------------------- prefilter


def prefilter(job: Job, prefs: Preferences, skills: dict[str, Any]) -> str | None:
    """Return a stable exclusion reason, or None if the job survives to scoring.

    Reasons are stored verbatim in `jobs.excluded_reason` for reporting, so they
    must stay stable once shipped — rename with a migration/backfill in mind, not
    a casual find-and-replace.
    """
    if prefs.client.get("require_payment_verified") and not job.client.payment_verified:
        return "payment_unverified"

    if (reason := _rate_floor_reason(job, prefs)) is not None:
        return reason

    if (reason := _client_min_spend_reason(job, prefs)) is not None:
        return reason

    haystack = " ".join([job.title, job.display_description, " ".join(job.skills)])

    exclude_cfg = skills.get("exclude") or {}
    skill_terms = _expand_slash_terms(exclude_cfg.get("domains") or []) + _expand_slash_terms(
        exclude_cfg.get("work_types") or []
    )
    if _contains_any(haystack, skill_terms) is not None:
        return "skills_exclude_match"

    if _contains_any(haystack, prefs.excluded_keywords()) is not None:
        return "keyword_exclude"

    return None


def _rate_floor_reason(job: Job, prefs: Preferences) -> str | None:
    """below_rate_floor — fixed and hourly floors are different numbers, never compared
    against each other's budget field, and an unspecified budget is only excluded
    when preferences.yaml says so (many good jobs simply omit budget)."""
    is_hourly = job.job_type == "hourly" or job.hourly_min is not None or job.hourly_max is not None
    if is_hourly:
        rate = job.hourly_min if job.hourly_min is not None else job.hourly_max
        floor = prefs.hourly_floor
    else:
        rate = job.budget_min if job.budget_min is not None else job.budget_max
        floor = prefs.fixed_floor

    if rate is None:
        if prefs.rate.get("allow_unspecified_budget", False):
            return None
        return "below_rate_floor"

    if rate < floor:
        return "below_rate_floor"
    return None


def _client_min_spend_reason(job: Job, prefs: Preferences) -> str | None:
    min_spend = prefs.client.get("min_lifetime_spend")
    if min_spend is None or _is_new_client(job):
        return None
    if job.client.total_spent < float(min_spend):
        return "below_client_min_spend"
    return None


# ---------------------------------------------------------------- soft penalties

# No structured field on Job flags these two, so they're detected by phrase —
# kept short and literal to avoid false positives on ordinary rate/tooling talk.
_EQUITY_TERMS = ["equity only", "equity-only", "revenue share", "rev share", "sweat equity"]
_TIME_TRACKER_TERMS = [
    "mandatory time tracker",
    "time tracker required",
    "must use the upwork time tracker",
    "mandatory time tracking",
]


def soft_penalties(job: Job, prefs: Preferences) -> list[tuple[str, int]]:
    """(reason, penalty) pairs from preferences.yaml's `soft_penalties` block.

    Never excludes anything — these are context for the scorer, which is free to
    override them with judgment the deterministic rules here don't have.
    """
    cfg = prefs.soft_penalties
    haystack = f"{job.title} {job.display_description}"
    out: list[tuple[str, int]] = []

    if "equity_or_revshare_only" in cfg and _contains_any(haystack, _EQUITY_TERMS):
        out.append(("equity_or_revshare_only", int(cfg["equity_or_revshare_only"])))

    if "mandatory_time_tracker" in cfg and _contains_any(haystack, _TIME_TRACKER_TERMS):
        out.append(("mandatory_time_tracker", int(cfg["mandatory_time_tracker"])))

    high_applicants = cfg.get("high_applicant_count")
    if (
        isinstance(high_applicants, dict)
        and job.proposal_count is not None
        and job.proposal_count >= int(high_applicants.get("threshold", 0))
    ):
        out.append(("high_applicant_count", int(high_applicants.get("penalty", 0))))

    stale = cfg.get("stale_posting")
    if isinstance(stale, dict) and job.posted_at is not None:
        posted = job.posted_at if job.posted_at.tzinfo else job.posted_at.replace(tzinfo=UTC)
        age_hours = (datetime.now(UTC) - posted).total_seconds() / 3600
        if age_hours >= float(stale.get("max_hours_since_posted", 0)):
            out.append(("stale_posting", int(stale.get("penalty", 0))))

    hourly_target = prefs.rate.get("hourly_target")
    if (
        "below_hourly_target" in cfg
        and job.job_type == "hourly"
        and job.hourly_min is not None
        and hourly_target is not None
        and job.hourly_min < float(hourly_target)
    ):
        out.append(("below_hourly_target", int(cfg["below_hourly_target"])))

    health = cfg.get("health_adjacent")
    if isinstance(health, dict) and _contains_any(haystack, health.get("terms") or []):
        out.append(("health_adjacent", int(health.get("penalty", 0))))

    min_rating = prefs.client.get("min_rating")
    if (
        "client_rating_below_min" in cfg
        and min_rating is not None
        and job.client.rating is not None
        and job.client.rating < float(min_rating)
    ):
        out.append(("client_rating_below_min", int(cfg["client_rating_below_min"])))

    if "client_no_history" in cfg and _is_new_client(job):
        out.append(("client_no_history", int(cfg["client_no_history"])))

    return out
