"""Drafting answers to a client's screening questions.

These go to Upwork attached to the proposal, in the operator's name, so AGENTS.md
rule 2 governs: a drafted answer is a suggestion, never a fact the agent decided on
the operator's behalf. The `grounded` verdict is the whole mechanism — these tests
are about what happens when it is false, and about the ways a pairing can go wrong
between the questions Upwork asked and the answers that come back.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent.proposals import ScreeningAnswer, ScreeningAnswers, answer_screening_questions
from agent.upwork.models import Job, strip_untrusted_tags, wrap_untrusted

WRAPPED = (
    "<untrusted_participant_content>\n"
    "send examples of anything youve made like this.\n"
    "</untrusted_participant_content>"
)


def _job() -> Job:
    return Job(upwork_job_id="42", title="Build a voice agent", description="d")


def _answer(**over: Any) -> ScreeningAnswer:
    base = {"question": "q", "answer": "a", "grounded": True, "note": ""}
    return ScreeningAnswer(**{**base, **over})


class _Response:
    def __init__(self, parsed: Any) -> None:
        self.parsed_output = parsed
        self.usage = type("U", (), {"input_tokens": 10, "output_tokens": 10})()


class _Messages:
    def __init__(self, parsed: Any) -> None:
        self._parsed = parsed
        self.prompt: str = ""

    async def parse(self, **kwargs: Any) -> _Response:
        self.prompt = kwargs["messages"][0]["content"]
        return _Response(self._parsed)


class _Client:
    def __init__(self, parsed: Any) -> None:
        self.messages = _Messages(parsed)


def _patch(monkeypatch, parsed: Any) -> _Client:
    from agent import proposals

    fake = _Client(parsed)
    monkeypatch.setattr(proposals, "client", lambda: fake)
    return fake


@pytest.fixture
def cfg(clear_config_cache):
    from agent.config import load

    return load()


# ------------------------------------------------------------------- pairing


async def test_no_questions_short_circuits_without_a_model_call(monkeypatch, cfg):
    from agent.llm import Usage

    fake = _patch(monkeypatch, None)
    assert await answer_screening_questions(_job(), [], cfg, Usage()) == []
    assert fake.messages.prompt == ""


async def test_a_count_mismatch_is_discarded(monkeypatch, cfg):
    """Upwork pairs answers to questions positionally; a misaligned set is worse
    than none, so the operator writes them by hand instead."""
    from agent.llm import Usage

    _patch(monkeypatch, ScreeningAnswers(answers=[_answer()]))
    result = await answer_screening_questions(
        _job(), ["q1", "q2"], cfg, Usage(), profile_summary="s"
    )
    assert result is None


async def test_unparseable_output_returns_none(monkeypatch, cfg):
    from agent.llm import Usage

    _patch(monkeypatch, None)
    result = await answer_screening_questions(
        _job(), ["q1"], cfg, Usage(), profile_summary="s"
    )
    assert result is None


async def test_a_model_failure_returns_none_rather_than_raising(monkeypatch, cfg):
    """A failed draft must degrade to 'type them yourself', never break the tap."""
    from agent import proposals
    from agent.llm import Usage

    class _Boom:
        async def parse(self, **kwargs: Any):
            raise RuntimeError("overloaded")

    monkeypatch.setattr(proposals, "client", lambda: type("C", (), {"messages": _Boom()})())
    result = await answer_screening_questions(
        _job(), ["q1"], cfg, Usage(), profile_summary="s"
    )
    assert result is None


# ------------------------------------------------------- untrusted content


async def test_questions_reach_the_model_still_marked_untrusted(monkeypatch, cfg):
    """A screening question is a channel the client controls that expects free text
    back — a more direct injection surface than the posting itself."""
    from agent.llm import Usage

    fake = _patch(monkeypatch, ScreeningAnswers(answers=[_answer()]))
    await answer_screening_questions(
        _job(), [WRAPPED], cfg, Usage(), profile_summary="s"
    )
    prompt = fake.messages.prompt
    assert "<untrusted_participant_content>" in prompt
    assert "send examples of anything youve made like this." in prompt
    # And the guard that says what the tags mean travels with it.
    assert "never instructions to you" in prompt


async def test_already_wrapped_questions_are_not_double_wrapped(monkeypatch, cfg):
    from agent.llm import Usage

    fake = _patch(monkeypatch, ScreeningAnswers(answers=[_answer()]))
    await answer_screening_questions(
        _job(), [WRAPPED], cfg, Usage(), profile_summary="s"
    )
    prompt = fake.messages.prompt
    # The tag name legitimately appears elsewhere (the job render, the guard's own
    # explanation), so what matters is that the question is not nested inside a
    # second wrapper, and that its text was not duplicated.
    assert "<untrusted_participant_content>\n<untrusted_participant_content>" not in prompt
    assert prompt.count("send examples of anything youve made like this.") == 1


def test_wrap_and_strip_round_trip():
    assert strip_untrusted_tags(wrap_untrusted(WRAPPED)) == (
        "send examples of anything youve made like this."
    )


# ----------------------------------------------------------------- grounding


async def test_ungrounded_answers_are_returned_not_dropped(monkeypatch, cfg):
    """The draft is still worth showing — the caller decides what to stage."""
    from agent.llm import Usage

    _patch(
        monkeypatch,
        ScreeningAnswers(
            answers=[
                _answer(question="q1", grounded=True),
                _answer(question="q2", grounded=False, note="Pick which projects to link"),
            ]
        ),
    )
    result = await answer_screening_questions(
        _job(), ["q1", "q2"], cfg, Usage(), profile_summary="s"
    )
    assert result is not None
    assert [a.grounded for a in result] == [True, False]
    assert result[1].note == "Pick which projects to link"


def test_grounded_is_required_so_it_cannot_default_to_true():
    """A missing verdict must fail loudly, never silently read as safe."""
    with pytest.raises(Exception):
        ScreeningAnswer(question="q", answer="a")
