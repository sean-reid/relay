from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.advice import (
    REASON_TEXT,
    AdviceRecord,
    AdviceUsage,
    NoAdvice,
    PassChanceReply,
    TierEstimate,
)
from relay_domain.schema import PUBLISHED

RUN = "2026-12-02T10-00-00Z-abcdef12"
ASKED = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
ANSWER: dict[str, Any] = {
    "model": "jev-1.14.0",
    "estimates": [{"task_id": "api", "policy": "small-code@1", "probability": 0.25}],
    "usage": {
        "input_tokens": 510,
        "output_tokens": 7,
        "cost_nanos": 21_420,
        "latency_seconds": 0.8,
        "attempts": 1,
    },
}


def record(**fields: Any) -> AdviceRecord:
    base = {
        "schema_version": "1.0",
        "run_id": RUN,
        "asked_at": ASKED,
        "wording_version": "1",
    }
    return AdviceRecord.model_validate({**base, **fields})


def test_an_answer_round_trips() -> None:
    held = record(**ANSWER)
    assert AdviceRecord.model_validate_json(held.model_dump_json()) == held
    assert held.reason is None


def test_a_reason_round_trips() -> None:
    held = record(reason="deadline")
    assert AdviceRecord.model_validate_json(held.model_dump_json()) == held
    assert held.estimates == ()


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"model": "jev-1.14.0"},
        {**ANSWER, "reason": "deadline"},
        {"reason": "deadline", "model": "jev-1.14.0"},
        {"reason": "no_key", "usage": ANSWER["usage"]},
        {**ANSWER, "estimates": ANSWER["estimates"] * 2},
        {"reason": "an exception's text"},
    ],
)
def test_a_record_is_an_answer_or_a_reason_and_nothing_between(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        record(**fields)


def test_a_probability_is_between_zero_and_one() -> None:
    bad = {**ANSWER, "estimates": [{**ANSWER["estimates"][0], "probability": 1.5}]}
    with pytest.raises(ValidationError):
        record(**bad)


def test_every_reason_has_a_sentence_and_the_contract_is_published() -> None:
    assert set(REASON_TEXT) == set(NoAdvice)
    assert PUBLISHED["routing-advice"] is AdviceRecord


def test_the_cut_brief_and_the_unasked_tasks_round_trip() -> None:
    held = record(
        **ANSWER,
        brief_cut=True,
        unasked=[
            {"task_id": "docs", "why": "documentation"},
            {"task_id": "x", "why": "too_many_tasks"},
        ],
    )
    assert AdviceRecord.model_validate_json(held.model_dump_json()) == held
    assert record(reason="brief").unasked == ()
    with pytest.raises(ValidationError):
        record(reason="brief", unasked=[{"task_id": "x", "why": "because"}])


def test_a_pass_chance_reply_holds_estimates_or_the_reason_for_none() -> None:
    asked = datetime(2026, 12, 12, tzinfo=UTC)
    estimate = TierEstimate(task_id="api", policy="standard-code@1", probability=0.5)
    spent = AdviceUsage(
        input_tokens=5, output_tokens=1, cost_nanos=9, latency_seconds=0.1, attempts=1
    )
    answered = PassChanceReply(
        wording_version="1", asked_at=asked, model="m", estimates=(estimate,), usage=spent
    )
    assert answered.reason is None
    refused = PassChanceReply(
        wording_version="1", asked_at=asked, reason=NoAdvice.DEADLINE, reason_text="late"
    )
    assert refused.estimates == ()
    with pytest.raises(ValueError, match="with its text"):
        PassChanceReply(wording_version="1", asked_at=asked, reason=NoAdvice.DEADLINE)
    with pytest.raises(ValueError, match="not both"):
        PassChanceReply(
            wording_version="1",
            asked_at=asked,
            model="m",
            estimates=(estimate,),
            usage=spent,
            reason=NoAdvice.DEADLINE,
            reason_text="late",
        )
