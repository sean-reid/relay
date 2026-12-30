"""A combined check whose base run keeps being cut blocks the run for its owner in the enduring
mode, and each answer does what it says."""

import contextlib
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from enduring_support import HOUR2, default_limits, go
from prove_support import replace
from question_support import Ticking
from slice_support import GOOD, OWNER, altered, submit_local_slice

from records_fixture import damage
from relay_controller.check_result import Executed, Fault, limit_line, sandbox_failed_line
from relay_controller.checks import LOCAL
from relay_controller.combine import UNJUDGED, Combining
from relay_controller.detecting import questions as notices_of
from relay_controller.feedback import answers
from relay_controller.local import ControllerError
from relay_controller.messages import Message
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.control import Wanted
from relay_domain.questions import CANCEL_RUN, STOP, TRY_AGAIN, Question, link_answerable
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import CandidateRecord
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_store.reading import workability
from repo_fixture import Repo

DIFF = "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n+reach(start) lists every state reachable from start\n"
RIGHT = altered(api=GOOD.tasks["api"])
TIMED_OUT = Executed(CheckOutcome.INCONCLUSIVE, None, limit_line(5), Fault.TIMED_OUT)
SANDBOX = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("docker went away"), Fault.SANDBOX
)


class CombinedBase:
    """The local runner, except that in the combined check each run of the snapshot check on the
    base tree ends as the next of `results` says, or as it really does once they have run out."""

    def __init__(self, *results: Executed | None) -> None:
        self.results = list(results)
        self.base_next = False
        self.combined = 0

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Any:
        if definition.expected_diff is None:
            return LOCAL.execute(definition, tree, log)
        if log.parent.name == "combined":
            self.base_next = True
            self.combined += 1
            return LOCAL.execute(definition, tree, log)
        base, self.base_next = self.base_next, False
        found = self.results.pop(0) if base and self.results else None
        if found is None:
            return LOCAL.execute(definition, tree, log)
        log.touch()
        return found


def acceptance(checks: dict[str, Any]) -> None:
    checks["schema_version"] = "1.2"
    replace(
        checks,
        "api-has-reach",
        adapter="snapshot",
        argv=["cat", "src/api.txt"],
        expected_diff="expected.diff",
        protected_paths=["expected.diff"],
    )


def limits(retries: int) -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        default_limits(run)
        run["execution"]["max_infrastructure_retries"] = retries

    return edit


def submitted(repo: Repo, store: LocalStore, retries: int = 2) -> str:
    repo.write("expected.diff", DIFF)
    repo.commit("add the expected diff")
    return submit_local_slice(repo, store, limits(retries), acceptance)


class Run:
    def __init__(
        self, repo: Repo, store: LocalStore, *results: Executed | None, retries: int = 2
    ) -> None:
        self.store, self.clock = store, Ticking()
        self.run_id = submitted(repo, store, retries)
        self.runner = CombinedBase(*results)

    def step(self, **options: Any) -> RunState:
        self.clock.wait(HOUR2)
        with contextlib.suppress(ControllerError):
            options = {"enduring": True, **options}
            go(self.store, self.run_id, self.clock, RIGHT, runner=self.runner, **options)
        return self.state

    def steps(self, count: int, **options: Any) -> RunState:
        for _ in range(count):
            self.step(**options)
        return self.state

    @property
    def state(self) -> RunState:
        return self.store.run(self.run_id).state

    @property
    def cuts(self) -> int:
        found = self.store.candidate(self.run_id)
        assert found is not None
        return found.base_cuts

    @property
    def asked(self) -> tuple[Question, ...]:
        return self.store.questions(self.run_id)

    def answer(self, text: str) -> None:
        (pending,) = [q for q in self.asked if q.pending]
        self.store.answer_question(pending, text, OWNER, self.clock())


def notices(run: Run, question: Question) -> list[Message]:
    found = notices_of(
        run.store.run(run.run_id), "demo", [question], question.asked_at - timedelta(seconds=1)
    )
    return list(found)


@pytest.mark.parametrize("retries", [0, 2])
def test_the_run_is_blocked_with_one_question_past_the_bound(
    store: LocalStore, repo: Repo, retries: int
) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 20, retries=retries)
    for cut in range(1, retries + 1):
        run.clock.wait(HOUR2)
        with pytest.raises(ControllerError, match=UNJUDGED):
            go(store, run.run_id, run.clock, RIGHT, runner=run.runner, enduring=True)
        assert (run.state, run.cuts, run.asked) == (RunState.VERIFYING, cut, ())
    assert run.step() is RunState.NEEDS_INPUT
    (question,) = run.asked
    assert question.choices == (TRY_AGAIN, CANCEL_RUN)
    assert question.task_id == "api"
    assert ("cut short 3 times in a row" if retries else "cut short once,") in question.text
    assert "api-has-reach" in question.text
    assert "timed out on the base tree" in question.text
    assert "api-has-reach 30 s" in question.text
    assert not link_answerable(question)
    found = workability(store, store.run(run.run_id))
    assert (found.workable, found.waiting) == (False, (question,))
    ran = run.runner.combined
    assert run.steps(3) is RunState.NEEDS_INPUT
    assert (run.runner.combined, run.asked) == (ran, (question,))
    (notice,) = notices(run, question)
    assert "question is waiting" in notice.title


def test_try_again_clears_the_count_and_the_run_goes_on(store: LocalStore, repo: Repo) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3)
    assert run.steps(3) is RunState.NEEDS_INPUT
    run.answer(TRY_AGAIN)
    assert workability(store, store.run(run.run_id)).workable
    assert run.step() is RunState.PUBLISHING
    assert run.cuts == 0
    assert answers(run.asked) == ()


def test_cuts_after_try_again_are_counted_from_zero_and_asked_again(
    store: LocalStore, repo: Repo
) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 20)
    run.steps(3)
    run.answer("go on")
    assert run.steps(1) is RunState.VERIFYING
    assert run.cuts == 1
    assert run.steps(2) is RunState.NEEDS_INPUT
    first, second = run.asked
    assert (first.pending, second.pending) == (False, True)
    assert first.question_id != second.question_id
    assert notices(run, first)[0].key != notices(run, second)[0].key


@pytest.mark.parametrize("text", [CANCEL_RUN, " cancel THE run ", STOP])
def test_the_cancel_answer_cancels_the_run(store: LocalStore, repo: Repo, text: str) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3)
    run.steps(3)
    ran = run.runner.combined
    run.answer(text)
    assert run.step() is RunState.CANCELLED
    assert run.runner.combined == ran
    assert {t.state for t in store.tasks(run.run_id)} == {TaskState.ACCEPTED}


def test_cancelling_the_blocked_run_closes_its_question(store: LocalStore, repo: Repo) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3)
    run.steps(3)
    control = LocalControl(store)
    control.request(run.run_id, Wanted.CANCELLED, OWNER, run.clock())
    assert run.step(control=control) is RunState.CANCELLED
    assert [q.pending for q in run.asked] == [False]


def test_a_resumed_run_still_waits_on_its_question(store: LocalStore, repo: Repo) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3)
    run.steps(3)
    control = LocalControl(store)
    control.request(run.run_id, Wanted.PAUSED, OWNER, run.clock())
    assert run.step(control=control) is RunState.PAUSED
    control.request(run.run_id, Wanted.RUNNING, OWNER, run.clock())
    ran = run.runner.combined
    assert run.step(control=control) is RunState.NEEDS_INPUT
    assert (run.runner.combined, len(run.asked)) == (ran, 1)


def test_the_deadline_waits_while_the_question_does(store: LocalStore, repo: Repo) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3)
    run.steps(3)
    run.clock.wait(timedelta(days=90))
    assert run.step() is RunState.NEEDS_INPUT
    run.answer(TRY_AGAIN)
    assert run.step() is RunState.PUBLISHING


def test_a_question_lost_to_a_crash_is_asked_again(
    store: LocalStore, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3)
    run.steps(2)
    with monkeypatch.context() as patched:

        def stop(*args: Any) -> None:
            raise KeyboardInterrupt

        patched.setattr(store, "ask", stop)
        with pytest.raises(KeyboardInterrupt):
            run.step()
    assert (run.state, run.asked) == (RunState.VERIFYING, ())
    ran = run.runner.combined
    assert run.step() is RunState.NEEDS_INPUT
    (question,) = run.asked
    assert "cut short 3 times in a row" in question.text
    assert run.runner.combined == ran


def test_a_judged_combined_check_clears_the_count(store: LocalStore, repo: Repo) -> None:
    run = Run(repo, store, TIMED_OUT, TIMED_OUT)
    run.steps(2)
    assert run.cuts == 2
    assert run.step() is RunState.PUBLISHING
    assert (run.cuts, run.asked) == (0, ())


def test_a_sandbox_failure_between_cuts_leaves_the_count(store: LocalStore, repo: Repo) -> None:
    run = Run(repo, store, TIMED_OUT, TIMED_OUT, SANDBOX, TIMED_OUT)
    run.steps(3)
    assert (run.state, run.cuts) == (RunState.VERIFYING, 2)
    assert run.step() is RunState.NEEDS_INPUT


def test_a_damaged_question_of_an_accepted_task_does_not_hold_the_answer(
    store: LocalStore, repo: Repo
) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3)
    run.steps(3)
    (question,) = run.asked
    store.ask([question.model_copy(update={"question_id": "api-9-1"})])
    damage(store, question.model_copy(update={"question_id": "api-9-1"}), "{broken")
    run.answer(TRY_AGAIN)
    assert run.step() is RunState.PUBLISHING


def test_a_new_candidate_clears_the_count(
    store: LocalStore, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(repo, store)
    source = store.run(run.run_id).source_commit
    counted = CandidateRecord(
        schema_version="1.0", run_id=run.run_id, base_commit=source, head=source, base_cuts=2
    )
    store.save_candidate(counted)

    def stop(self: Combining) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(Combining, "_combined", stop)
    with pytest.raises(KeyboardInterrupt):
        run.step()
    found = store.candidate(run.run_id)
    assert found is not None
    assert found.head != source
    assert found.base_cuts == 0


def test_the_default_mode_fails_the_run_and_counts_nothing(store: LocalStore, repo: Repo) -> None:
    run = Run(repo, store, *[TIMED_OUT] * 3, retries=0)
    assert run.step(enduring=False) is RunState.FAILED
    assert (run.cuts, run.asked) == (0, ())
