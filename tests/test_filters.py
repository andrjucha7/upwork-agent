"""Behavioural tests for the prefilter (agent.filters), against the real config
in config/preferences.yaml and config/skills.yaml — not invented thresholds.

Note: bootstrap.enabled is true and contracts_won (0) < disable_after_contracts (5)
in the shipped config, so Preferences.hourly_floor/.fixed_floor currently resolve
to the *bootstrap* floors (30 / 350), not rate.hourly_min/fixed_min (50 / 500).
"""

from __future__ import annotations

import yaml
import pytest

from agent.config import CONFIG_DIR, Preferences
from agent.filters import prefilter, soft_penalties
from agent.upwork.models import Client, Job


def _load_yaml(name: str) -> dict:
    return yaml.safe_load((CONFIG_DIR / name).read_text(encoding="utf-8")) or {}


@pytest.fixture(scope="module")
def prefs() -> Preferences:
    return Preferences(**_load_yaml("preferences.yaml"))


@pytest.fixture(scope="module")
def skills() -> dict:
    return _load_yaml("skills.yaml")


def _job(**overrides) -> Job:
    client_kwargs = overrides.pop("client_kwargs", {})
    client_kwargs.setdefault("payment_verified", True)
    client_kwargs.setdefault("total_spent", 5000)
    defaults = dict(
        upwork_job_id="1",
        title="AI agent development for internal tooling",
        description="We need help with agentic workflows and MCP servers.",
        job_type="hourly",
        hourly_min=60.0,
        skills=["Python"],
        client=Client(**client_kwargs),
    )
    defaults.update(overrides)
    return Job(**defaults)


# --------------------------------------------------------------------------- prefilter


def test_clean_job_passes(prefs, skills):
    job = _job()
    assert prefilter(job, prefs, skills) is None


def test_payment_unverified_excluded(prefs, skills):
    job = _job(client_kwargs={"payment_verified": False, "total_spent": 5000})
    assert prefilter(job, prefs, skills) == "payment_unverified"


def test_fixed_job_below_fixed_floor_excluded(prefs, skills):
    """Bootstrap is active in the shipped config, so the effective fixed floor is
    bootstrap.fixed_floor (350), not rate.fixed_min (500)."""
    assert prefs.fixed_floor == 350
    job = _job(job_type="fixed", hourly_min=None, budget_min=300.0)
    assert prefilter(job, prefs, skills) == "below_rate_floor"


def test_hourly_job_below_hourly_floor_excluded(prefs, skills):
    assert prefs.hourly_floor == 30
    job = _job(job_type="hourly", hourly_min=20.0)
    assert prefilter(job, prefs, skills) == "below_rate_floor"


def test_unspecified_budget_passes_when_allowed(prefs, skills):
    """preferences.yaml sets rate.allow_unspecified_budget: true, so a job with no
    budget stated at all must survive the floor check rather than being treated as
    a $0 job (many good jobs simply omit budget)."""
    assert prefs.rate.get("allow_unspecified_budget") is True
    job = _job(job_type="hourly", hourly_min=None, hourly_max=None)
    assert prefilter(job, prefs, skills) is None


def test_skills_exclude_match(prefs, skills):
    """skills.yaml exclude.work_types includes WordPress — a hard block."""
    job = _job(title="WordPress plugin customization", description="Fix a WordPress plugin bug.")
    assert prefilter(job, prefs, skills) == "skills_exclude_match"


def test_keyword_exclude(prefs, skills):
    """preferences.yaml hard_excludes includes the keyword 'unpaid test'."""
    job = _job(description="This is an unpaid test to see if you're a good fit.")
    assert prefilter(job, prefs, skills) == "keyword_exclude"


@pytest.mark.parametrize(
    "text",
    [
        "We need expertise in applied cryptography for this project.",
        "Looking for someone comfortable with cryptographic protocols.",
    ],
)
def test_word_boundary_prevents_substring_false_positive(prefs, skills, text):
    """'crypto' is a hard-exclude domain term, but a naive substring check would
    also match 'cryptography'/'cryptographic', wrongly excluding non-crypto work.
    The prefilter must use \\b word-boundary matching so only the standalone word
    'crypto' trips the exclude."""
    job = _job(description=text)
    assert prefilter(job, prefs, skills) is None


def test_standalone_crypto_term_does_exclude(prefs, skills):
    job = _job(title="Build a crypto trading dashboard", description="Track crypto prices live.")
    assert prefilter(job, prefs, skills) == "skills_exclude_match"


# ------------------------------------------------------ floors are never crossed


def test_fixed_budget_never_compared_against_hourly_floor():
    """A $500 fixed job must be evaluated against the fixed floor, never the hourly
    floor — the two are different numbers on different scales and crossing them
    would either wrongly exclude cheap-looking fixed jobs or let underpriced
    hourly jobs slip through."""
    prefs = Preferences(rate={"hourly_min": 1000, "fixed_min": 10})
    skills = {}
    # $500 fixed: way below the (irrelevant) hourly floor of 1000, but comfortably
    # above the real fixed floor of 10 -> must pass.
    fixed_job = _job(job_type="fixed", hourly_min=None, budget_min=500.0)
    assert prefilter(fixed_job, prefs, skills) is None

    # $500/hr hourly: comfortably above the (irrelevant) fixed floor of 10, but
    # below the real hourly floor of 1000 -> must be excluded.
    hourly_job = _job(job_type="hourly", hourly_min=500.0)
    assert prefilter(hourly_job, prefs, skills) == "below_rate_floor"


# --------------------------------------------------------------------------- soft_penalties


def test_soft_penalty_equity_only(prefs):
    job = _job(description="This is an equity only arrangement, no cash comp.")
    penalties = dict(soft_penalties(job, prefs))
    assert penalties.get("equity_or_revshare_only") == prefs.soft_penalties["equity_or_revshare_only"]


def test_soft_penalty_below_hourly_target(prefs):
    """rate.hourly_target is 55; a $40/hr job is above the hard floor (35 while
    bootstrapping) but below the target, so it should get the soft penalty, not
    a hard exclude."""
    job = _job(job_type="hourly", hourly_min=40.0)
    assert prefilter(job, prefs, _load_yaml_skills()) is None
    penalties = dict(soft_penalties(job, prefs))
    assert penalties.get("below_hourly_target") == prefs.soft_penalties["below_hourly_target"]


def _load_yaml_skills() -> dict:
    return _load_yaml("skills.yaml")
