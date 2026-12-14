"""What the agent is told and what it can ask: the prompt, the assignment file, the report."""

import importlib.util
import json
import sys
import types
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from scripted import REPORT, ScriptedSandbox, writes

from bundle_fixture import Bundle
from records_fixture import T0, damage, make_task, move, submit_run
from relay_controller.feedback import EARLIER_ENTRY
from relay_controller.questions import blocked_question, classified
from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Answered, Assignment, Feedback
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState, TaskState
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_store.local import LocalStore
from relay_worker import Report, SdkWorker
from relay_worker.models import AssignmentFile
from relay_worker.run import RefusedError, refuse_unless_ready
from relay_worker.sdk_worker import AGENT_MAIN

ASKED = {
    "kind": "conflict",
    "text": "The check wants A and the brief wants B. Under A I add a flag, under B I do not.",
    "choices": ["A", "B"],
}
BLOCKED = REPORT | {"status": "blocked", "summary": "The check contradicts the brief."}


@pytest.fixture
def agent_main(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """The sandbox script, loaded under a stand-in for the SDK it imports and never calls."""
    stand_in = types.ModuleType("claude_agent_sdk")
    for name in (
        "AssistantMessage",
        "ClaudeAgentOptions",
        "ResultMessage",
        "StreamEvent",
        "SystemMessage",
        "TextBlock",
        "query",
    ):
        setattr(stand_in, name, object)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", stand_in)
    spec = importlib.util.spec_from_file_location("agent_main_under_test", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def described(assignment: Assignment) -> dict[str, Any]:
    sent = AssignmentFile(
        task_id=assignment.task.id,
        attempt=assignment.number,
        goal=assignment.task.goal,
        brief=assignment.brief,
        writable_paths=assignment.task.writable_paths,
        feedback=assignment.feedback,
        notes=assignment.notes,
        answers=assignment.answers,
        model="m",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        result_schema={},
    )
    found: dict[str, Any] = json.loads(sent.model_dump_json())
    return found


def test_the_prompt_lists_each_failing_id_on_its_own_line(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    feedback = (
        Feedback(
            attempt=1,
            check_id="held-proof",
            lines=("held-out check held-proof failed", "case-1: expected 1", "case-2: expected 1"),
        ),
        Feedback(attempt=2, check_id="api-has-reach", lines=("exited with status 1",)),
    )
    text = agent_main.prompt(described(replace(assignment, feedback=feedback)))
    assert (
        "Earlier attempts at this task failed these checks:\n"
        "- attempt 1, check held-proof:\n"
        "  - held-out check held-proof failed\n"
        "  - case-1: expected 1\n"
        "  - case-2: expected 1\n"
        "- attempt 2, check api-has-reach:\n"
        "  - exited with status 1"
    ) in text


def test_the_prompt_carries_the_notes_and_the_answers(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    held = replace(
        assignment,
        feedback=(),
        notes=("I chose the plain wording", "the parser is in src/parse.txt"),
        answers=(Answered(question="Which wins?", answer="The brief"),),
    )
    text = agent_main.prompt(described(held))
    assert (
        "Notes the earlier attempts left for this one:\n"
        "- I chose the plain wording\n"
        "- the parser is in src/parse.txt"
    ) in text
    assert (
        "The owner answered your earlier questions:\n- Question: Which wins?\n  Answer: The brief"
        in text
    )
    assert "failed these checks" not in text


def test_the_prompt_renders_an_omitted_answers_marker_as_a_plain_line(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    held = replace(
        assignment,
        answers=(
            Answered(question="2 earlier answers not shown", answer=""),
            Answered(question="Which wins?", answer="The brief"),
        ),
    )
    text = agent_main.prompt(described(held))
    assert (
        "The owner answered your earlier questions:\n"
        "- 2 earlier answers not shown\n"
        "- Question: Which wins?\n"
        "  Answer: The brief"
    ) in text


def test_the_prompt_renders_the_omitted_attempts_marker_as_a_plain_line(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    feedback = (
        Feedback(attempt=2, check_id=EARLIER_ENTRY, lines=("2 earlier attempts not shown",)),
        Feedback(attempt=3, check_id="held-proof", lines=("case-1: expected 1",)),
    )
    text = agent_main.prompt(described(replace(assignment, feedback=feedback)))
    assert (
        "Earlier attempts at this task failed these checks:\n"
        "- 2 earlier attempts not shown\n"
        "- attempt 3, check held-proof:\n"
        "  - case-1: expected 1"
    ) in text
    assert "check earlier-attempts" not in text


def test_the_prompt_leaves_out_what_a_first_attempt_does_not_have(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    text = agent_main.prompt(described(replace(assignment, feedback=())))
    for absent in ("failed these checks", "Notes the earlier", "owner answered"):
        assert absent not in text


def test_the_prompt_says_when_to_ask_and_when_not_to(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    text = agent_main.prompt(described(assignment))
    for said in (
        "Decide anything the task leaves open yourself",
        "do not ask: stop with status failed",
        "what you tried and what blocks it",
        "feedback contradicts the brief",
        "Never pick a side in a conflict between a check and the brief",
        "stop with status blocked and one or more questions",
        "conflict, scope, dependency, or other",
        "at least two alternatives",
        "Each alternative is an entry in choices",
        "short label of at most 80 characters, six entries at most",
        "one per line, starting with the same label",
        "Never leave the alternatives only in the text",
        "Do not offer an option to stop or cancel the task: the owner always has one",
        "A spent model budget ends the attempt, so do not ask for more",
    ):
        assert said in text


def test_the_prompt_does_not_offer_the_stuck_kind(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    assert "stuck" not in agent_main.ASKING


def test_the_assignment_file_carries_feedback_notes_and_answers(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    held = replace(
        assignment,
        notes=("a note",),
        answers=(Answered(question="Which wins?", answer="The brief"),),
    )
    sandbox = ScriptedSandbox(writes())
    make_worker(sandbox).work(held)
    (call,) = sandbox.calls
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    assert sent.feedback == held.feedback
    assert (sent.notes, sent.answers) == (held.notes, held.answers)


def test_the_owners_hints_go_from_the_assignment_into_the_prompt_as_guidance(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, agent_main: types.ModuleType
) -> None:
    held = replace(
        assignment, hints=("the bug is in the lexer", "leave the parser\nand its tests alone")
    )
    sandbox = ScriptedSandbox(writes())
    make_worker(sandbox).work(held)
    (call,) = sandbox.calls
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    assert sent.hints == held.hints
    text = agent_main.prompt(json.loads(call["files"]["assignment.json"]))
    assert (
        "Guidance from the owner, given while the task ran:\n"
        "- the bug is in the lexer\n"
        "- leave the parser\n"
        "  and its tests alone\n"
        "It is guidance only and never changes the checks, the files you may change, the scope "
        "or the budget."
    ) in text
    assert text.index("Guidance from the owner") < text.index(agent_main.ASKING)


def test_a_prompt_with_no_hints_has_no_guidance_section(
    agent_main: types.ModuleType, assignment: Assignment
) -> None:
    assert "Guidance from the owner" not in agent_main.prompt(described(assignment))


def test_a_report_with_questions_comes_back_as_the_result(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    sandbox = ScriptedSandbox(writes(BLOCKED | {"questions": [ASKED]}))
    result = make_worker(sandbox).work(assignment)
    assert result.status is ResultStatus.BLOCKED
    assert result.questions == (
        AskedQuestion(kind=QuestionKind.CONFLICT, text=ASKED["text"], choices=("A", "B")),
    )
    (call,) = sandbox.calls
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    assert "questions" in sent.result_schema["properties"]


def test_a_question_with_its_options_in_the_text_is_stored_with_choices(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    text = "The check wants A and the brief wants B. (a) Follow the check (b) Follow the brief"
    asked = {"kind": "conflict", "text": text}
    result = make_worker(ScriptedSandbox(writes(BLOCKED | {"questions": [asked]}))).work(assignment)
    (question,) = result.questions
    assert question.choices == ("(a) Follow the check", "(b) Follow the brief")
    assert question.text == (
        "The check wants A and the brief wants B.\n(a) Follow the check\n(b) Follow the brief"
    )


def test_the_report_schema_tells_the_agent_that_alternatives_are_choices(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    sandbox = ScriptedSandbox(writes(BLOCKED))
    make_worker(sandbox).work(assignment)
    (call,) = sandbox.calls
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    choices = sent.result_schema["$defs"]["ReportedQuestion"]["properties"]["choices"]
    assert "Alternatives are never left only in the text" in choices["description"]


def test_the_report_schema_offers_no_stuck_kind(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    sandbox = ScriptedSandbox(writes(BLOCKED))
    make_worker(sandbox).work(assignment)
    (call,) = sandbox.calls
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    kinds = sent.result_schema["$defs"]["ReportedQuestion"]["properties"]["kind"]["enum"]
    assert kinds == ["conflict", "scope", "dependency", "other"]
    assert "stuck" not in json.dumps(sent.result_schema)


def test_a_report_that_uses_the_stuck_kind_is_a_counted_give_up_not_a_crash(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    stuck = {"kind": "stuck", "text": "Keep going?", "choices": ["Yes", "No"]}
    sandbox = ScriptedSandbox(writes(BLOCKED | {"questions": [stuck]}))
    result = make_worker(sandbox).work(assignment)
    assert [q.kind for q in result.questions] == [QuestionKind.STUCK]
    stored = classified(result)
    assert (stored.status, stored.reported_status) == (ResultStatus.FAILED, ResultStatus.BLOCKED)
    assert (stored.questions, stored.unsent) == ((), ("Keep going?",))
    assert not stored.asks


def test_a_blocked_report_without_questions_is_still_accepted(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    result = make_worker(ScriptedSandbox(writes(BLOCKED))).work(assignment)
    assert (result.status, result.questions) == (ResultStatus.BLOCKED, ())
    assert Report.model_validate(BLOCKED).questions == ()


@pytest.mark.parametrize(
    "questions",
    [
        [{**ASKED, "kind": "whim"}],
        [{**ASKED, "choices": list("abcdefg")}],
        [{**ASKED, "text": ""}],
        [ASKED] * 11,
    ],
)
def test_a_malformed_question_makes_the_report_invalid(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, questions: list[Any]
) -> None:
    sandbox = ScriptedSandbox(writes(BLOCKED | {"questions": questions}))
    with pytest.raises(WorkerCrashError, match=r"result\.json is invalid"):
        make_worker(sandbox).work(assignment)


def test_a_waiting_run_whose_blocked_task_has_no_question_is_given_one_and_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStore(tmp_path / "store")
    run_id = submit_run(store, Bundle())
    run = store.run(run_id)
    for later in (RunState.RUNNING, RunState.NEEDS_INPUT):
        run = move(store, run, later)
    task = make_task(store, run_id)
    for step in (TaskState.READY, TaskState.BLOCKED):
        task = move(store, task, step)
    assert store.questions(run_id) == ()
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setenv(PROVIDER_KEY_ENV, "not-a-real-key")
    with pytest.raises(RefusedError, match=r"waits for answers to: rust-implementation-0-1"):
        refuse_unless_ready(store, run_id)
    (question,) = store.questions(run_id)
    assert (question.task_id, question.asked_by) == ("rust-implementation", Asker.CONTROLLER)


def blocked_run(store: LocalStore, tasks: tuple[str, ...]) -> tuple[str, list[Question]]:
    run_id = submit_run(store, Bundle())
    run = store.run(run_id)
    for later in (RunState.RUNNING, RunState.NEEDS_INPUT):
        run = move(store, run, later)
    asked = []
    for task_id in tasks:
        task = make_task(store, run_id, task_id)
        for step in (TaskState.READY, TaskState.BLOCKED):
            task = move(store, task, step)
        asked.append(blocked_question(task, "stuck", [], T0))
    store.ask(asked)
    return run_id, asked


def refused(store: LocalStore, run_id: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setenv(PROVIDER_KEY_ENV, "not-a-real-key")
    with pytest.raises(RefusedError) as caught:
        refuse_unless_ready(store, run_id)
    return str(caught.value)


def test_a_run_with_waiting_and_damaged_questions_names_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStore(tmp_path / "store")
    run_id, (waiting, broken) = blocked_run(store, ("alpha", "beta"))
    damage(store, broken)
    assert refused(store, run_id, monkeypatch) == (
        f"run {run_id} waits for answers to: {waiting.question_id}; "
        f"cannot read: {broken.question_id}"
    )


def test_a_run_with_only_a_damaged_question_says_it_cannot_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStore(tmp_path / "store")
    run_id, (broken,) = blocked_run(store, ("alpha",))
    damage(store, broken)
    assert refused(store, run_id, monkeypatch) == f"run {run_id} cannot read: {broken.question_id}"
