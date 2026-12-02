from datetime import UTC, datetime
from typing import Any

import pytest

from bundle_fixture import Bundle, built, submit_stored
from relay_domain.advice import REASON_TEXT, AdviceRecord, NoAdvice
from relay_domain.events import Actor, ActorKind
from relay_store.local import LocalStore
from relay_store.report import render

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
ANSWER: dict[str, Any] = {
    "model": "jev-1.14.0",
    "estimates": [
        {"task_id": "rust-implementation", "policy": "small-code@1", "probability": 0.25},
        {"task_id": "rust-implementation", "policy": "top-code@1", "probability": 0.9},
    ],
    "usage": {
        "input_tokens": 510,
        "output_tokens": 7,
        "cost_nanos": 21_420,
        "latency_seconds": 0.8,
        "attempts": 2,
    },
}


def advice(run_id: str, **fields: Any) -> AdviceRecord:
    base = {"schema_version": "1.0", "run_id": run_id, "asked_at": T0, "wording_version": "1"}
    return AdviceRecord.model_validate({**base, **fields})


def queued(store: LocalStore, bundle: Bundle) -> str:
    return submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run.run_id


def test_a_run_without_advice_says_none_was_asked(store: LocalStore, bundle: Bundle) -> None:
    report = built(store, queued(store, bundle))
    assert report["advice"] is None
    assert "## Routing advice\n\nNo advice was asked for this run.\n" in render(report)


def test_the_advice_is_shown_per_task_and_tier(store: LocalStore, bundle: Bundle) -> None:
    run_id = queued(store, bundle)
    store.save_advice(advice(run_id, **ANSWER))
    report = built(store, run_id)
    assert report["advice"]["model"] == "jev-1.14.0"
    assert report["advice"]["reason_text"] is None
    text = render(report)
    assert (
        "Asked 2026-11-25 04:00 PST under wording version 1, answered by jev-1.14.0: "
        "510 input and 7 output tokens, $0.00002142, 0.80 s, 2 attempts."
    ) in text
    assert "| rust-implementation | small-code@1 | 0.25 |" in text
    assert "| rust-implementation | top-code@1 | 0.90 |" in text


@pytest.mark.parametrize("reason", list(NoAdvice))
def test_each_reason_for_no_advice_is_shown(
    store: LocalStore, bundle: Bundle, reason: NoAdvice
) -> None:
    run_id = queued(store, bundle)
    store.save_advice(advice(run_id, reason=reason.value))
    report = built(store, run_id)
    assert report["advice"]["reason"] == reason.value
    section = render(report).split("## Routing advice")[1].split("\n## ")[0]
    assert f"under wording version 1: {REASON_TEXT[reason]}.\n" in section
    assert "| Task |" not in section


def test_advice_that_cannot_be_read_does_not_fail_the_report(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = queued(store, bundle)
    (store.root / "runs" / run_id / "advice.json").write_text("{not json", "utf-8")
    text = render(built(store, run_id))
    assert "The advice is unavailable: the stored advice cannot be read." in text


def test_the_text_made_for_publishing_leaves_the_advice_out(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = queued(store, bundle)
    store.save_advice(advice(run_id, **ANSWER))
    report = built(store, run_id)
    assert "Routing advice" in render(report)
    assert "Routing advice" not in render(report, safe=lambda value: value)


def test_a_cut_brief_and_tasks_not_asked_about_are_shown(store: LocalStore, bundle: Bundle) -> None:
    run_id = queued(store, bundle)
    unasked = [{"task_id": "documentation", "why": "documentation"}]
    store.save_advice(advice(run_id, **ANSWER, brief_cut=True, unasked=unasked))
    text = render(built(store, run_id))
    assert "The brief was cut before it was sent." in text
    assert "No question was asked about: documentation (documentation)." in text


def test_a_run_with_nothing_to_ask_says_which_tasks_were_left_out(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = queued(store, bundle)
    unasked = [{"task_id": "documentation", "why": "too_many_tasks"}]
    store.save_advice(advice(run_id, reason="no_code_tasks", unasked=unasked))
    text = render(built(store, run_id))
    assert "not asked: the run has no code or proof task." in text
    assert "No question was asked about: documentation (too_many_tasks)." in text
