"""Tests for agent.upwork.models, using realistic payload fixtures.

Payload shapes below mirror real observed `find_jobs` / `action: get` responses per
the module docstring, not the (irregular) official docs.
"""

from __future__ import annotations

import pytest

from agent.upwork.models import (
    Job,
    SearchPage,
    _UNTRUSTED_CLOSE,
    _UNTRUSTED_OPEN,
    _money,
    strip_untrusted_tags,
)

# ------------------------------------------------------------------- fixtures


def _search_job(**overrides):
    base = {
        "id": "~01abc123",
        "title": "Build an AI voice agent",
        "description_snippet": "We need someone to build...",
        "url": "https://www.upwork.com/jobs/~01abc123",
        "job_type": "HOURLY",
        "experience_level": "EXPERT",
        "duration": "3 to 6 months",
        "workload": "Full time",
        "hourly_budget_type": "client-specified range",
        "budget": "45.00",
        "skills": ["Python", "AI Agents"],
        "proposal_count": 5,
        "published_date": "2026-08-30T12:00:00Z",
        "client": {
            "country": "United States",
            "rating": 4.8,
            "total_reviews": 12,
            "total_hires": 9,
            "total_posted_jobs": 10,
            "total_spent": "$6,251.23",
            "verification_status": "VERIFIED",
        },
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------- money parsing


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("$6,251.23", 6251.23),
        ("14759.75", 14759.75),
        ("$0.00", 0.0),
        (None, None),
        (50, 50.0),
        (50.5, 50.5),
        ("", None),
        ("-", None),
    ],
)
def test_money_parsing(raw, expected):
    assert _money(raw) == expected


# ------------------------------------------------------- hourly zero-budget bug guard


def test_hourly_zero_budget_means_unspecified_not_free():
    """Real bug guard: Upwork sends budget 0.0 on hourly postings to mean 'no rate
    stated', not literally $0/hr. Reading it as a literal zero would put every such
    job below the hourly rate floor and silently discard most of the hourly market.
    See Job.from_search's comment on this exact case."""
    job = Job.from_search(_search_job(budget="0.0", hourly_budget_type="no rate stated"))
    assert job.hourly_min is None
    assert job.budget_display == "budget unspecified"


def test_fixed_zero_budget_also_treated_as_unspecified():
    job = Job.from_search(_search_job(job_type="FIXED", budget="0.0"))
    assert job.budget_min is None
    assert job.budget_display == "budget unspecified"


# --------------------------------------------------------------- verification status


def test_verified_payment_status_true():
    job = Job.from_search(_search_job())
    assert job.client.payment_verified is True


def test_missing_verification_status_defaults_false():
    payload = _search_job()
    del payload["client"]["verification_status"]
    job = Job.from_search(payload)
    assert job.client.payment_verified is False


# ------------------------------------------------------------------------- skills


def test_skills_absent_becomes_empty_list_not_none():
    payload = _search_job()
    del payload["skills"]
    job = Job.from_search(payload)
    assert job.skills == []


def test_skills_present_is_preserved():
    job = Job.from_search(_search_job(skills=["Python", "n8n"]))
    assert job.skills == ["Python", "n8n"]


# ------------------------------------------------------------- prompt-injection boundary


def test_safe_description_wraps_untagged_text():
    """safe_description is the prompt-injection boundary: every model prompt that
    shows client-authored text must use it, never the bare description, so the
    model knows where untrusted content begins and ends."""
    job = Job(upwork_job_id="1", title="t", description="plain client text")
    result = job.safe_description
    assert _UNTRUSTED_OPEN in result
    assert _UNTRUSTED_CLOSE in result
    assert "plain client text" in result


def test_safe_description_does_not_double_wrap_already_tagged_text():
    text = f"{_UNTRUSTED_OPEN}\nalready tagged\n{_UNTRUSTED_CLOSE}"
    job = Job(upwork_job_id="1", title="t", description=text)
    result = job.safe_description
    assert result.count(_UNTRUSTED_OPEN) == 1
    assert result.count(_UNTRUSTED_CLOSE) == 1


def test_strip_untrusted_tags_removes_wrapper():
    text = f"{_UNTRUSTED_OPEN}\nhello\n{_UNTRUSTED_CLOSE}"
    assert strip_untrusted_tags(text) == "hello"


def test_strip_untrusted_tags_noop_on_plain_text():
    assert strip_untrusted_tags("hello") == "hello"


# --------------------------------------------------------- fixed vs hourly budgets


def test_fixed_job_budget_goes_to_budget_min_not_hourly():
    job = Job.from_search(_search_job(job_type="FIXED", budget="1200.00"))
    assert job.budget_min == 1200.00
    assert job.hourly_min is None


def test_hourly_job_budget_goes_to_hourly_min_not_fixed():
    job = Job.from_search(_search_job(job_type="HOURLY", budget="45.00"))
    assert job.hourly_min == 45.00
    assert job.budget_min is None


# ------------------------------------------------------------------------- to_row


def test_to_row_columns_match_db_insert_columns():
    """to_row()'s keys must exactly match _JOB_COLUMNS in agent.db — the insert
    statement builds its column list and its VALUES list positionally from that
    tuple, keyed off job.get(c). A mismatch here would silently insert None for
    every column whose name differs, or raise a KeyError building the SQL text
    depending on which side drifted."""
    from agent.db import _JOB_COLUMNS

    job = Job.from_search(_search_job())
    row = job.to_row()
    assert set(row.keys()) == set(_JOB_COLUMNS)


def test_to_row_columns_match_migration_jobs_table():
    """Cross-check independently against migrations/001_init.sql's jobs table
    (excluding server-managed columns not produced by the model: id, excluded_reason,
    detail_fetched, first_seen_at, last_seen_at)."""
    from agent.config import MIGRATIONS_DIR

    sql = (MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8")
    # crude column extraction: find the `jobs (` block and grab leading identifiers
    start = sql.index("CREATE TABLE jobs")
    end = sql.index(");", start)
    body = sql[start:end]
    columns = set()
    for line in body.splitlines()[1:]:
        line = line.strip().rstrip(",")
        if not line or line.startswith("--"):
            continue
        columns.add(line.split()[0])

    server_managed = {
        "id",
        "excluded_reason",
        "detail_fetched",
        "first_seen_at",
        "last_seen_at",
    }
    expected = columns - server_managed

    job = Job.from_search(_search_job())
    assert set(job.to_row().keys()) == expected


# --------------------------------------------------------------------- SearchPage


def test_search_page_parses_graphql_style_pageinfo():
    raw = {
        "jobs": [_search_job()],
        "pageInfo": {"hasNextPage": True, "endCursor": "cursor123"},
    }
    page = SearchPage.parse(raw)
    assert page.has_next is True
    assert page.cursor == "cursor123"
    assert len(page.jobs) == 1


def test_search_page_parses_flat_hasmore_style():
    raw = {
        "jobs": [_search_job()],
        "hasMore": True,
        "next_cursor": "abc",
    }
    page = SearchPage.parse(raw)
    assert page.has_next is True
    assert page.cursor == "abc"


def test_search_page_no_next_page():
    raw = {"jobs": [_search_job()], "pageInfo": {"hasNextPage": False}}
    page = SearchPage.parse(raw)
    assert page.has_next is False
    assert page.cursor is None


# --------------------------------------------------------------------- merge_detail


def test_merge_detail_overrides_snippet_and_sets_detail_fetched():
    job = Job.from_search(_search_job())
    assert job.detail_fetched is False

    detail_raw = {
        "data": {
            "marketplaceJobPosting": {
                "content": {
                    "title": "Build an AI voice agent (full)",
                    "description": "The full, untruncated description text.",
                },
                "url": "https://www.upwork.com/jobs/~01abc123",
                "contractTerms": {
                    "contractType": "HOURLY",
                    "experienceLevel": "EXPERT",
                    "hourlyContractTerms": {
                        "hourlyBudgetMin": {"rawValue": "45.00"},
                        "hourlyBudgetMax": {"rawValue": "65.00"},
                    },
                },
                "activityStat": {
                    "jobActivity": {"invitesSent": 3, "totalHired": 1},
                },
                "clientCompanyPublic": {
                    "timezone": "America/New_York",
                    "country": {"name": "United States"},
                },
            }
        },
        "client_record": {
            "spend_total": "7000.00",
            "feedback_score": 4.9,
            "feedback_count": 15,
            "contracts_total": 10,
            "hours_total": 500,
        },
        "preferred_qualifications": {
            "min_job_success_score": 90,
            "min_hours_worked": 1000,
        },
        "connects_cost": 6,
        "can_apply": True,
    }

    merged = job.merge_detail(detail_raw)
    assert merged.detail_fetched is True
    assert merged.description == "The full, untruncated description text."
    assert merged.title == "Build an AI voice agent (full)"
    assert merged.hourly_min == 45.00
    assert merged.hourly_max == 65.00
    assert merged.connects_cost == 6
    assert merged.can_apply is True
    assert merged.client.total_spent == 7000.00


def _detail_with_terms(terms: dict) -> dict:
    return {"data": {"marketplaceJobPosting": {"contractTerms": terms}}}


def test_merge_detail_accepts_bare_numeric_hourly_budgets():
    """The live API sends `hourlyBudgetMin: 10`, not `{"rawValue": "10"}`.

    Reaching for `.rawValue` unconditionally raised AttributeError, which the
    pipeline swallowed as "detail fetch failed" — so every hourly job was silently
    dropped before a proposal was written. Both shapes must parse.
    """
    job = Job.from_search(_search_job())
    merged = job.merge_detail(
        _detail_with_terms(
            {
                "contractType": "HOURLY",
                "hourlyContractTerms": {"hourlyBudgetMin": 10, "hourlyBudgetMax": 15},
            }
        )
    )
    assert merged.hourly_min == 10.0
    assert merged.hourly_max == 15.0
    assert merged.job_type == "hourly"


def test_merge_detail_accepts_bare_numeric_fixed_budget():
    job = Job.from_search(_search_job())
    merged = job.merge_detail(
        _detail_with_terms(
            {"contractType": "FIXED", "fixedPriceContractTerms": {"amount": 750}}
        )
    )
    assert merged.budget_min == 750.0


def test_merge_detail_still_accepts_the_wrapped_shape():
    job = Job.from_search(_search_job())
    merged = job.merge_detail(
        _detail_with_terms(
            {
                "contractType": "FIXED",
                "fixedPriceContractTerms": {"amount": {"rawValue": "750.00"}},
            }
        )
    )
    assert merged.budget_min == 750.0
