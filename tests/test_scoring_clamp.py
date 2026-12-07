"""The scoring schema must survive an out-of-range score.

Haiku returned score=0 against the live API. `messages.parse` raises on the whole
batch when one entry violates the schema, so a single bad score discarded every job
scored alongside it while the run still reported success. These tests pin the clamp.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent.scoring import JobScore, ScoreBatch


def _score(value):
    return JobScore(job_id="123", score=value, reasoning="r")


@pytest.mark.parametrize(
    ("given", "expected"),
    [(0, 1), (-5, 1), (1, 1), (7, 7), (10, 10), (11, 10), (99, 10)],
)
def test_scores_are_clamped_into_range(given, expected):
    assert _score(given).score == expected


def test_the_exact_production_failure_now_parses():
    """score=0 in a batch previously raised and lost every sibling job."""
    batch = ScoreBatch.model_validate(
        {
            "scores": [
                {"job_id": "a", "score": 8, "reasoning": "good"},
                {"job_id": "b", "score": 0, "reasoning": "bad"},
                {"job_id": "c", "score": 5, "reasoning": "mid"},
            ]
        }
    )
    assert [s.score for s in batch.scores] == [8, 1, 5]


@pytest.mark.parametrize("bad", ["seven", None, 3.5, [7]])
def test_non_integers_still_fail_loudly(bad):
    """Clamping is only for out-of-range ints. Coercing anything else is guesswork."""
    with pytest.raises(ValidationError):
        _score(bad)


def test_the_model_is_still_told_the_range():
    """ge/le must stay in the emitted JSON schema, or the model loses the constraint."""
    schema = JobScore.model_json_schema()["properties"]["score"]
    assert schema.get("minimum") == 1
    assert schema.get("maximum") == 10
