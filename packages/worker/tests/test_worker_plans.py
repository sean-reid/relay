"""The real agent_main.py, the Agent SDK and its CLI, the real gateway and a scripted provider
say a task is too big, plan its split, and let the controller run the plan to a join.

Needs the optional dependency group: uv run --group agent pytest packages/worker
"""

import importlib
import importlib.util
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest
from local_sandbox import LocalSandbox
from question_support import Ticking
from scripted import ScriptedSandbox, agent_answers, evidence_of, writes
from slice_support import PLANNED, SPLIT, init_repo, submit_slice_to

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment, Planner
from relay_controller.workspace import Workspace
from relay_domain.manifest import TaskKind
from relay_domain.results import ResultStatus
from relay_domain.routes import DEFAULT_ROUTES
from relay_domain.splitting import SplitPlan, sub_tasks
from relay_domain.states import AttemptState, RunState, TaskState
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import Serving
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_worker import RouteError, SdkWorker
from relay_worker.models import ShownReport, plan_schema
from relay_worker.run import _MonthWatch
from relay_worker.sdk_worker import AGENT_MAIN

if os.environ.get("RELAY_REQUIRE_AGENT") == "1":
    importlib.import_module("claude_agent_sdk")
else:
    pytest.importorskip("claude_agent_sdk")

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
SPLITTABLE = "This task may be split."
PLANNING = "found this task too big for one attempt"
FAILED = {
    "status": "failed",
    "summary": "reach and the state names are two separate notes",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
    "too_big": True,
}
DONE = {
    "status": "candidate",
    "summary": "wrote the note",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
STRAY = "src/stray.txt"
STEPS = {
    "Describe reach in src/api.txt.": "printf 'reach(start) lists the states\\n' > src/api.txt",
    "Name the task states in src/state.txt.": "printf 'ready: where a task starts\\n' > src/state.txt",
    "Join the two notes in src/joined.txt.": "printf 'both are described\\n' > src/joined.txt",
    "Describe the API notes.": "mkdir -p docs && printf '# Guide\\n\\nCall reach.\\n' > docs/guide.md",
}


def guarded(command: str) -> str:
    return f"test ! -e {STRAY} && {command}"


def first_message(body: dict[str, Any]) -> str:
    return json.dumps(body["messages"][0])


def plan_json() -> dict[str, Any]:
    return PLANNED.plans["api"].model_dump(mode="json", exclude_none=True, exclude={"budget_usd"})


def parts(body: dict[str, Any]) -> Any:
    """The provider's answer for whichever task the session was started for."""
    asked = first_message(body)
    if PLANNING in asked:
        return agent_answers(f"ls && printf stray > {STRAY}", plan_json())(body)
    for goal, command in STEPS.items():
        if goal in asked:
            return agent_answers(guarded(command), DONE)(body)
    return agent_answers("ls", FAILED)(body)


@pytest.fixture
def scripted(upstream: tuple[FakeUpstream, str]) -> Iterator[FakeUpstream]:
    fake, _ = upstream
    fake.requests.clear()
    fake.responder = parts
    yield fake
    fake.responder = None


def splittable(assignment: Assignment) -> Assignment:
    return replace(
        assignment,
        can_split=True,
        attempt_id=f"{assignment.task.id}-{assignment.attempt_id}",
        feedback=(),
    )


def tools_of(body: dict[str, Any]) -> set[str]:
    return {tool["name"] for tool in body["tools"]}


def test_a_task_that_may_split_is_told_when_it_is_too_big_and_says_so(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    given = splittable(assignment)
    result = make_worker(LocalSandbox()).work(given)

    assert (result.status, result.too_big, result.candidate_commit) == (
        ResultStatus.FAILED,
        True,
        None,
    )
    first = first_message(scripted.sent()[0]["body"])
    assert SPLITTABLE in first
    assert "Never set too_big with another status" in first
    (shown,) = [t for t in scripted.sent()[0]["body"]["tools"] if "StructuredOutput" in t["name"]]
    assert "too_big" in shown["input_schema"]["properties"]
    assert evidence_of(tmp_path, given)["outcome"] == "failed"


def test_a_task_that_may_not_split_is_not_told_it_can(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
) -> None:
    given = replace(assignment, attempt_id="plain-1")
    make_worker(LocalSandbox()).work(given)
    assert SPLITTABLE not in first_message(scripted.sent()[0]["body"])


def test_too_big_on_a_candidate_is_dropped_and_the_attempt_goes_on_as_a_candidate(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
) -> None:
    scripted.responder = agent_answers("true", DONE | {"too_big": True})
    result = make_worker(LocalSandbox()).work(splittable(assignment))
    assert (result.status, result.too_big) == (ResultStatus.CANDIDATE, False)
    assert result.candidate_commit is not None


def test_a_planning_session_reads_without_editing_and_returns_the_plan_it_was_asked_for(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    task = assignment.task.model_copy(
        update={"id": "api", "may_split": True, "acceptance_checks": ("api-covers-both",)}
    )
    given = replace(assignment, task=task, attempt_id="api-2", number=2)
    worker = make_worker(LocalSandbox())
    assert isinstance(worker, Planner)

    plan = worker.plan(given)

    assert plan == SplitPlan.model_validate(plan_json())
    assert plan.budget_usd is None
    body = scripted.sent()[0]["body"]
    assert not {"Write", "Edit"} & tools_of(body)
    assert {"Read", "Glob", "Grep", "Bash"} <= tools_of(body)
    asked = first_message(body)
    assert PLANNING in asked
    assert "api-covers-both" in asked
    assert 'parent is \\"api\\"' in asked
    assert "Do not do the task" in asked
    (shown,) = [t for t in body["tools"] if "StructuredOutput" in t["name"]]
    assert shown["input_schema"]["properties"].keys() == plan_schema()["properties"].keys()
    assert "budget_usd" not in shown["input_schema"]["properties"]
    assert evidence_of(tmp_path, given)["outcome"] == "planned"
    assert evidence_of(tmp_path, given)["requests"] == 2


def test_a_plan_that_is_not_a_plan_is_a_crash_of_the_planning_attempt(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
) -> None:
    backwards = plan_json()
    backwards["tasks"][0]["depends_on"] = ["join"]
    scripted.responder = agent_answers("ls", backwards)
    given = splittable(assignment)
    with pytest.raises(WorkerCrashError, match="the agent's plan is invalid"):
        make_worker(LocalSandbox()).plan(given)


def test_a_plan_session_that_ends_with_no_plan_is_not_a_plan(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
) -> None:
    scripted.responder = lambda body: [{"type": "text", "text": "I would split it."}]
    given = splittable(assignment)
    with pytest.raises(WorkerCrashError, match="no plan came out"):
        make_worker(LocalSandbox()).plan(given)


def test_a_documentation_task_is_never_planned(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    sandbox = ScriptedSandbox(writes())
    document = assignment.task.model_copy(update={"kind": TaskKind.DOCUMENTATION})
    with pytest.raises(RouteError, match="not a code or proof task"):
        make_worker(sandbox).plan(replace(assignment, task=document))
    assert sandbox.calls == []


def test_the_schema_the_agent_is_shown_carries_the_flag_and_the_plan_without_a_budget() -> None:
    assert "too_big" in ShownReport.model_json_schema()["properties"]
    assert "budget_usd" not in plan_schema()["properties"]
    assert {"parent", "summary", "tasks", "proposed_decisions"} <= set(plan_schema()["properties"])
    lemma = plan_schema()["$defs"]["Lemma"]["properties"]
    assert {"proof_file", "theorem", "statement", "allowed_axioms"} == set(lemma)


class Watching(SdkWorker):
    """The real worker, remembering the tree each planning session was given."""

    trees: ClassVar[list[Path]] = []
    strays: ClassVar[list[bool]] = []

    def plan(self, assignment: Assignment) -> SplitPlan:
        found = super().plan(assignment)
        Watching.trees.append(assignment.tree)
        Watching.strays.append((assignment.tree / STRAY).exists())
        return found


def ledger(store: LocalStore, run_id: str, task_id: str) -> Decimal:
    reader = FileEvidence(store.scratch)
    total = Decimal(0)
    for attempt in store.attempts(run_id, task_id):
        found = reader.read_one(run_id, task_id, attempt.attempt_id)
        assert found is not None
        assert found.body is not None
        total += Decimal(json.loads(found.body)["ledger_usd"])
    return total


def test_the_controller_runs_the_plan_a_real_session_made_to_a_join(
    scripted: FakeUpstream,
    gateway: Serving,
    tmp_path: Path,
) -> None:
    Watching.trees, Watching.strays = [], []
    store = LocalStore(tmp_path / "store")
    run_id = submit_slice_to(init_repo(tmp_path / "project"), store, store, fixture=SPLIT)
    run_manifest = store.manifest(store.run(run_id).input_revision)
    closed: list[str] = []
    made: list[Any] = []

    def make(workspace: Workspace) -> Any:
        worker = _MonthWatch(
            Watching(
                LocalSandbox(),
                gateway,
                workspace.commit_all,
                budget=run_manifest.budget,
                execution=run_manifest.execution,
                month_limit_usd=Decimal("50.00"),
                evidence_dir=tmp_path / "evidence",
                evidence=FileEvidence(store.scratch),
                clock=lambda: T0,
            ),
            closed,
        )
        made.append(worker)
        return worker

    record = carry(*seam(store), run_id, make, Ticking())

    assert isinstance(made[0], Planner)
    assert record.state is RunState.PUBLISHING
    tasks = {task.task_id: task for task in store.tasks(run_id)}
    assert {name: task.state for name, task in tasks.items()} == dict.fromkeys(
        ["api", "api-reach", "api-state", "api-join", "guide"], TaskState.ACCEPTED
    )
    first, planning = store.attempts(run_id, "api")
    assert first.state is AttemptState.REJECTED
    assert first.result is not None
    assert first.result.too_big is True
    assert planning.state is AttemptState.ACCEPTED
    assert planning.plan is not None
    assert planning.plan.task_id(planning.plan.join) == "api-join"
    assert tasks["api"].joined_by == "api-join"
    assert tasks["api"].accepted_commit == tasks["api-join"].accepted_commit

    (decided,) = store.attempts(run_id, "api-join")
    assert [check.check_id for check in decided.checks] == ["api-covers-both"]
    (reach,) = store.attempts(run_id, "api-reach")
    assert [check.check_id for check in reach.checks] == ["reach-described"]

    asked = [first_message(entry["body"]) for entry in scripted.sent()]
    assert sum(PLANNING in text for text in asked) == 2
    assert sum(SPLITTABLE in text for text in asked) >= 1
    planning_calls = [e for e in scripted.sent() if PLANNING in first_message(e["body"])]
    assert all(not {"Write", "Edit"} & tools_of(e["body"]) for e in planning_calls)

    assert Watching.strays == [True]
    assert not Watching.trees[0].exists()

    parent = next(task for task in run_manifest.tasks if task.id == "api")
    left = parent.model_budget_usd - ledger(store, run_id, "api")
    assert ledger(store, run_id, "api") > 0
    assert planning.plan.budget_usd == left
    shares = sum(sub.model_budget_usd for sub in sub_tasks(parent, planning.plan))
    assert 0 < shares <= left


def test_a_session_that_keeps_answering_with_a_plan_that_does_not_fit_the_schema_is_cut_off(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    bad = plan_json() | {"tasks": plan_json()["tasks"][:1]}

    def stubborn(body: dict[str, Any]) -> Any:
        (name,) = [t["name"] for t in body["tools"] if "StructuredOutput" in t["name"]]
        return [{"type": "tool_use", "id": "toolu_fake03", "name": name, "input": bad}]

    scripted.responder = stubborn
    given = splittable(assignment)
    route = DEFAULT_ROUTES["standard-code@1"].model_copy(update={"max_turns": 4})
    worker = make_worker(LocalSandbox(), routes={given.task.route_policy: route})
    with pytest.raises(WorkerCrashError, match="no plan came out"):
        worker.plan(given)
    assert 1 < len(scripted.sent()) <= 5
    assert evidence_of(tmp_path, given)["ledger_nanos"] > 0


def agent_main() -> Any:
    spec = importlib.util.spec_from_file_location("agent_main_for_plans", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def described(**more: Any) -> dict[str, Any]:
    return {
        "task_id": "api",
        "goal": "g",
        "brief": "b",
        "writable_paths": ["src/**"],
        **more,
    }


def test_the_split_paragraph_is_for_a_task_that_can_still_be_split() -> None:
    prompt = agent_main().prompt
    assert SPLITTABLE in prompt(described(kind="code", may_split=True))
    assert SPLITTABLE not in prompt(described(kind="code", may_split=False))
    assert SPLITTABLE in prompt(described(kind="lean_proof", may_split=True))


def test_the_plan_rules_for_a_proof_task_ask_for_lemmas_and_not_command_checks() -> None:
    prompt = agent_main().prompt
    proof = prompt(described(kind="lean_proof", planning=True, acceptance_checks=["a-check"]))
    assert "Every step but the join has a lemma and no added_check" in proof
    assert "copies the lemmas it needs into its file" in proof
    assert "a plain command check" not in proof
    code = prompt(described(kind="code", planning=True, acceptance_checks=["a-check"]))
    assert "a plain command check" in code
    assert "has a lemma" not in code


def test_the_plan_rules_say_a_path_outside_the_task_goes_to_the_owner() -> None:
    text = agent_main().prompt(described(planning=True, acceptance_checks=["a-check"]))
    assert "does not run until the owner allows it" in text
    assert "refused" not in text
