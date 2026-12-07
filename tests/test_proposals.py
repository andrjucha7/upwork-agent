"""Pure-function tests for agent.proposals.extract_requirements.

write_proposal and analyze_profile call the Anthropic API and are intentionally
not tested here.
"""

from __future__ import annotations

from agent.proposals import extract_requirements
from agent.upwork.models import Job


def _job_with_description(description: str) -> Job:
    return Job(upwork_job_id="1", title="t", description=description)


def test_start_your_proposal_with_word_is_extracted():
    job = _job_with_description(
        "We get a lot of copy-paste applications. To filter them out, please "
        "start your proposal with the word BANANA so we know you read this."
    )
    result = extract_requirements(job)
    assert result is not None
    assert "start your proposal with the word" in result.lower()


def test_prove_you_read_this_is_extracted():
    job = _job_with_description(
        "This is a detailed brief. To prove you read this, mention your favorite "
        "programming language in your first sentence."
    )
    result = extract_requirements(job)
    assert result is not None
    assert "to prove you read" in result.lower()


def test_no_requirements_returns_none():
    """A posting with no screening instructions must return None, not an empty
    string or empty list — proposals.py treats None as 'None stated.' downstream."""
    job = _job_with_description(
        "We are looking for an experienced developer to build an internal tool. "
        "Budget is flexible for the right candidate."
    )
    assert extract_requirements(job) is None


def test_overlapping_instructions_are_deduped():
    """Two patterns can both match the same sentence (e.g. 'start your proposal'
    phrasing that also reads as an 'include the word' instruction elsewhere in the
    text); duplicates must be collapsed rather than repeated in the output shown
    to the writer and the operator."""
    text = (
        "Please start your proposal with the word PINEAPPLE. "
        "Again: start your proposal with the word PINEAPPLE or it will be ignored."
    )
    job = _job_with_description(text)
    result = extract_requirements(job)
    assert result is not None
    items = result.split(" | ")
    assert len(items) == len(set(items))


def test_multiple_distinct_requirements_are_both_present():
    text = (
        "Start your proposal with the word MANGO. "
        "Also, to prove you read this, tell us your timezone."
    )
    job = _job_with_description(text)
    result = extract_requirements(job)
    assert result is not None
    assert "|" in result  # two distinct instructions joined
