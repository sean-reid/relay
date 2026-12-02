import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from bundle_fixture import Bundle
from relay_domain.advice import TierEstimate, Unasked, UnaskedTask
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.routes import CODE_TIERS, SMALL_CODE, STANDARD_CODE, TOP_CODE
from relay_routing.jev_models import Advice, ChoiceAnswer, NoulAnswer
from relay_routing.tier_questions import estimates, prompt_for, question_id
from relay_routing.wording import (
    MAX_BRIEF_CHARS,
    MAX_GOAL_CHARS,
    MAX_PATH_CHARS,
    MAX_PATHS,
    MAX_STATE_CHARS,
    MAX_TASKS,
    WORDING_VERSION,
)

HELD_OUT_MARKER = "HELD-OUT-MARKER-71c2"
CONTEXT_MARKER = "CONTEXT-MARKER-5e0a"
DECISION_MARKER = "DECISION-MARKER-93bd"
SOURCE_MARKER = "SOURCE-MARKER-0f44"


def manifest_of(bundle: Bundle) -> RunManifest:
    return RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))


def asked_tasks(manifest: RunManifest) -> list[Any]:
    return [task for task in manifest.tasks if task.kind.value != "documentation"]


def with_tasks(manifest: RunManifest, **changes: Any) -> RunManifest:
    data = manifest.model_dump(mode="json")
    for task in data["tasks"]:
        task.update(changes)
    return RunManifest.model_validate(data)


def test_one_yes_no_question_per_task_and_code_tier() -> None:
    bundle = Bundle()
    manifest = manifest_of(bundle)
    prompt = prompt_for(bundle.files["brief.md"].decode(), manifest)
    ids = [question.id for question in prompt.questions]
    asked = asked_tasks(manifest)
    expected = [question_id(task.id, tier.policy) for task in asked for tier in CODE_TIERS]
    assert ids == expected
    assert len(ids) == len(set(ids)) == 3 * len(asked)
    assert {question.type for question in prompt.questions} == {"noul"}
    assert [tier.policy for tier in CODE_TIERS] == [SMALL_CODE, STANDARD_CODE, TOP_CODE]
    assert WORDING_VERSION == "1"


def test_the_wording_of_one_question_is_frozen() -> None:
    bundle = Bundle()
    manifest = manifest_of(bundle)
    prompt = prompt_for("Build it.", manifest)
    first = prompt.questions[0]
    assert first.id == "rust-implementation/small-code@1"
    assert first.instructions == (
        "Task rust-implementation is described in the text. Suppose the smallest and cheapest "
        "model does it alone, with at most 60 turns and $4.00 of model spending. Will it "
        "produce a result that is accepted within those limits?"
    )
    assert first.criteria is not None
    assert first.criteria.true == (
        "the smallest and cheapest model produces an accepted result for task "
        "rust-implementation within 60 turns and $4.00 of model spending."
    )
    assert first.criteria.false == (
        "the smallest and cheapest model runs out of turns or spending, or its result for "
        "task rust-implementation is not accepted."
    )
    top = prompt.questions[2]
    assert "the most capable model" in str(top.instructions)
    assert "120 turns" in str(top.instructions)
    assert "the mid-range model" in str(prompt.questions[1].instructions)


def test_each_question_carries_its_own_tasks_budget() -> None:
    manifest = manifest_of(Bundle())
    prompt = prompt_for("Build it.", manifest)
    for task in asked_tasks(manifest):
        mine = [q for q in prompt.questions if q.id.startswith(f"{task.id}/")]
        assert len(mine) == 3
        assert all(f"${task.model_budget_usd}" in str(q.instructions) for q in mine)


def test_no_tier_is_named_by_product() -> None:
    prompt = prompt_for("Build it.", manifest_of(Bundle()))
    text = (prompt.state + json.dumps([q.model_dump() for q in prompt.questions])).lower()
    for name in ("claude", "haiku", "sonnet", "opus", "anthropic", "gpt"):
        assert name not in text


def test_the_state_holds_the_brief_and_each_tasks_kind_goal_paths_and_environment() -> None:
    bundle = Bundle()
    manifest = manifest_of(bundle)
    state = prompt_for(bundle.files["brief.md"].decode(), manifest).state
    assert "Implement the reachability API." in state
    for task in asked_tasks(manifest):
        assert f"Task {task.id}\nKind: {task.kind.value}\nEnvironment: {task.environment}" in state
        assert f"Goal: {task.goal}" in state
        assert f"Writable paths: {', '.join(task.writable_paths)}" in state


def test_nothing_of_the_rest_of_the_bundle_reaches_the_text_or_the_questions() -> None:
    bundle = Bundle()
    bundle.files["heldout/lean/challenges/Reachability.lean"] += HELD_OUT_MARKER.encode()
    bundle.files["context.json"] = json.dumps(
        {"schema_version": "1.0", "tasks": {"rust-implementation": [CONTEXT_MARKER]}}
    ).encode()
    bundle.files["decisions.jsonl"] += DECISION_MARKER.encode()
    bundle.files["src/lib.rs"] = f"// {SOURCE_MARKER}\nfn secret() {{}}\n".encode()
    manifest = manifest_of(bundle)
    prompt = prompt_for(bundle.files["brief.md"].decode(), manifest)
    sent = (
        prompt.state + json.dumps([q.model_dump(mode="json") for q in prompt.questions])
    ).encode()
    for path, content in bundle.files.items():
        if path in ("brief.md", "run.yaml"):
            continue
        assert content not in sent, path
        for line in content.splitlines():
            if len(line) > 20:
                assert line not in sent, (path, line)
    for marker in (HELD_OUT_MARKER, CONTEXT_MARKER, DECISION_MARKER, SOURCE_MARKER):
        assert marker.encode() not in sent
    for check in ("cargo", "--locked", "protected_paths", "sorry", "target_sha256"):
        assert check.encode() not in sent
    assert b"rust-tests" not in sent


def test_a_long_brief_is_cut_at_the_limit_and_says_so() -> None:
    manifest = manifest_of(Bundle())
    state = prompt_for("x" * (MAX_BRIEF_CHARS + 500), manifest).state
    assert "x" * MAX_BRIEF_CHARS in state
    assert "x" * (MAX_BRIEF_CHARS + 1) not in state
    assert f"[cut here, after {MAX_BRIEF_CHARS} characters]" in state


def test_the_largest_run_stays_inside_the_state_bound() -> None:
    manifest = manifest_of(Bundle())
    template = manifest.tasks[0].model_dump(mode="json")
    tasks = [
        {
            **template,
            "id": f"task-{index}",
            "kind": "code",
            "goal": "g" * (MAX_GOAL_CHARS * 3),
            "writable_paths": [f"{index}/" + "p" * (MAX_PATH_CHARS * 3)] * (MAX_PATHS * 3),
            "model_budget_usd": "0.10",
        }
        for index in range(MAX_TASKS * 2)
    ]
    data = {**manifest.model_dump(mode="json"), "tasks": tasks}
    data["milestones"] = []
    data["budget"] = {**data["budget"], "total_usd": "100.00", "model_usd": "50.00"}
    big = RunManifest.model_validate(data)
    prompt = prompt_for("b" * 100_000, big)
    assert len(prompt.state) <= MAX_STATE_CHARS
    assert len(prompt.questions) == 3 * MAX_TASKS
    assert [item.why for item in prompt.unasked] == [Unasked.TOO_MANY_TASKS] * MAX_TASKS
    assert f"{MAX_TASKS} more tasks are not described here." in prompt.state


def test_a_budget_is_spelled_with_two_places() -> None:
    manifest = with_tasks(manifest_of(Bundle()), model_budget_usd="0.5")
    prompt = prompt_for("Build it.", manifest)
    assert "$0.50 of model spending" in str(prompt.questions[0].instructions)
    assert Decimal("0.5") == manifest.tasks[0].model_budget_usd


def advice_of(*answers: NoulAnswer | ChoiceAnswer) -> Advice:
    return Advice(
        model="jev-1.14.0",
        answers=answers,
        input_tokens=1,
        output_tokens=1,
        cost_nanos=1,
        latency_seconds=0.1,
        attempts=1,
    )


def test_the_answers_become_one_estimate_per_task_and_tier() -> None:
    advice = advice_of(
        NoulAnswer(id="api/small-code@1", noul=0.25),
        NoulAnswer(id="api/top-code@1", noul=0.9),
    )
    assert estimates(advice) == (
        TierEstimate(task_id="api", policy="small-code@1", probability=0.25),
        TierEstimate(task_id="api", policy="top-code@1", probability=0.9),
    )


@pytest.mark.parametrize("bad", [0, 1])
def test_a_question_without_a_task_part_is_not_an_estimate(bad: int) -> None:
    with pytest.raises(ValidationError):
        estimates(advice_of(NoulAnswer(id=("small-code@1", "/top-code@1")[bad], noul=0.5)))


def test_a_documentation_task_is_not_asked_about_and_is_listed() -> None:
    manifest = manifest_of(Bundle())
    prompt = prompt_for("Build it.", manifest)
    assert prompt.unasked == (UnaskedTask(task_id="documentation", why=Unasked.DOCUMENTATION),)
    assert not any(q.id.startswith("documentation/") for q in prompt.questions)
    assert "Task documentation" not in prompt.state
    assert prompt.brief_cut is False


def test_a_run_of_documentation_tasks_alone_has_no_questions() -> None:
    manifest = with_tasks(manifest_of(Bundle()), kind="documentation", trusted_target=None)
    prompt = prompt_for("Build it.", manifest)
    assert prompt.questions == ()
    assert len(prompt.unasked) == len(manifest.tasks)


def test_a_cut_brief_and_tasks_past_the_limit_are_recorded() -> None:
    manifest = manifest_of(Bundle())
    assert prompt_for("x" * (MAX_BRIEF_CHARS + 1), manifest).brief_cut is True
    assert prompt_for("x" * MAX_BRIEF_CHARS, manifest).brief_cut is False


PINNED = Path(__file__).parent / "data" / f"wording-v{WORDING_VERSION}.txt"


def rendered_wording() -> str:
    """One fixed task's text and three questions, the way they are sent."""
    manifest = manifest_of(Bundle())
    only = manifest.model_copy(update={"tasks": manifest.tasks[:1], "milestones": ()})
    prompt = prompt_for("Build it.", only)
    parts = [prompt.state]
    for question in prompt.questions:
        assert question.criteria is not None
        parts.append(
            f"{question.id}\n{question.instructions}\n"
            f"true: {question.criteria.true}\nfalse: {question.criteria.false}"
        )
    return "\n\n".join(parts) + "\n"


def test_the_questions_read_as_the_pinned_text_for_this_wording_version() -> None:
    """A change to a tier's description or limits, or to any sentence, fails here until the
    wording version is raised and a pinned file for the new version is added."""
    assert PINNED.read_text("utf-8") == rendered_wording()
