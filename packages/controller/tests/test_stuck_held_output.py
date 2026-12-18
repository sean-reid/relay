"""The owner of a stuck task sees which held-out tests failed; the next attempt never does."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from held_out_support import SECRET, submit_held_out
from question_support import Ticking

from bundle_fixture import seam
from relay_controller.feedback import HELD_OPEN, worker_safe
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import QuestionKind
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.local import LocalStore
from repo_fixture import Repo

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
WRONG = Step(write={"src/api.txt": "nothing useful\n"}, summary="tried")
RIGHT = Step(write={"src/api.txt": "reach: the sink, the source and the loop\n"}, summary="done")
PATTERN = "case-[0-9]+: expected [0-9]+"


class Seeing(ScriptedWorker):
    def __init__(self, script: Script, commit: Callable[[Path, str], str], seen: list[Any]) -> None:
        super().__init__(script, commit)
        self.seen = seen

    def work(self, assignment: Assignment) -> Any:
        self.seen.append(assignment)
        return super().work(assignment)


def more_attempts(directory: Path) -> None:
    path = directory / "run.yaml"
    run = yaml.safe_load(path.read_text())
    run["execution"]["max_semantic_attempts_per_task"] = 4
    path.write_text(yaml.safe_dump(run, sort_keys=False))


def pattern(value: str | None) -> Callable[[dict[str, Any]], None]:
    def change(checks: dict[str, Any]) -> None:
        held = next(item for item in checks["checks"] if item["id"] == "api-held-out")
        if value is None:
            held.pop("feedback_pattern")
        else:
            held["feedback_pattern"] = value

    return change


def work(
    store: LocalStore, repo: Repo, steps: tuple[Step, ...], seen: list[Any], run_id: str
) -> RunRecord:
    script = Script(tasks={"api": steps})
    return carry(
        *seam(store),
        run_id,
        lambda workspace: Seeing(script, workspace.commit_all, seen),
        Ticking(),
        scripted=True,
    )


def submitted(store: LocalStore, repo: Repo, value: str | None = PATTERN) -> str:
    return submit_held_out(repo, store, pattern(value), held=more_attempts)


def test_the_stuck_question_lists_what_the_pattern_matched_in_the_held_out_output(
    store: LocalStore, repo: Repo
) -> None:
    run_id = submitted(store, repo)
    seen: list[Any] = []
    assert work(store, repo, (WRONG, WRONG, RIGHT), seen, run_id).state is RunState.NEEDS_INPUT
    (question,) = store.questions(run_id)
    assert question.kind is QuestionKind.STUCK
    assert f"{HELD_OPEN}\napi-held-out:\n- case-1: expected 1\n- case-2: expected 1\n" in (
        question.text
    )
    assert "- case-3: expected 1\n" in question.text
    assert SECRET not in question.text


def test_the_next_attempt_is_told_nothing_the_owner_was_shown(
    store: LocalStore, repo: Repo
) -> None:
    run_id = submitted(store, repo)
    seen: list[Any] = []
    work(store, repo, (WRONG, WRONG, RIGHT), seen, run_id)
    (question,) = store.questions(run_id)
    store.answer_question(question, question.choices[0], OWNER, Ticking()())
    assert work(store, repo, (WRONG, WRONG, RIGHT), seen, run_id).state is RunState.PUBLISHING
    third = seen[2]
    assert third.answers
    assert third.answers[0].answer == question.choices[0]
    assert "Failing checks:" in third.answers[0].question
    told = repr((third.answers, third.feedback, third.notes, third.hints))
    assert "case-1" not in told
    assert HELD_OPEN not in told
    assert [
        (f.attempt, f.check_id, f.lines)
        for f in third.feedback
        if f.attempt == 2 and f.check_id == "api-held-out"
    ] == [(2, "api-held-out", ("held-out check api-held-out failed", "no test name could be read"))]


def test_without_a_pattern_no_held_out_section_is_shown(store: LocalStore, repo: Repo) -> None:
    run_id = submitted(store, repo, None)
    seen: list[Any] = []
    work(store, repo, (WRONG, WRONG, RIGHT), seen, run_id)
    (question,) = store.questions(run_id)
    assert HELD_OPEN not in question.text


def test_the_held_out_section_is_dropped_whole_or_cut_short_from_what_the_worker_sees() -> None:
    fenced = f"before\n{HELD_OPEN}\nunit:\n- x\nEnd of the held-out check output.\nafter"
    assert worker_safe(fenced) == "before\n\nafter"
    assert worker_safe(f"before\n{HELD_OPEN}\nunit:\n- x") == "before\n"
    assert worker_safe("plain") == "plain"
