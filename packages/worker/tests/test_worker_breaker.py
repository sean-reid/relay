"""The real agent_main.py, the Agent SDK and its CLI, the real gateway and a scripted provider try
to break a run's result once its checks pass, inside the budget the manifest set for it.

Needs the optional dependency group: uv run --group agent pytest packages/worker
"""

import importlib
import importlib.util
import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ReadTimeoutError
from local_sandbox import LocalSandbox
from question_support import Ticking
from scripted import ScriptedSandbox, agent_answers
from slice_support import init_repo, show, submit_slice_to

from bundle_fixture import seam
from relay_controller.breaking import Breaking
from relay_controller.local import carry
from relay_controller.scripted import OutageError, WorkerCrashError
from relay_controller.session import RetryError
from relay_controller.worker import Assignment, AttemptHeldError
from relay_controller.workspace import Workspace
from relay_domain.breaker import Finding
from relay_domain.manifest import Task, TaskKind
from relay_domain.money import to_nanos
from relay_domain.states import RunState
from relay_gateway.admission import run_scope, task_scope
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import Serving
from relay_store.errors import StoreUnavailableError
from relay_store.evidence import EVIDENCE_DIRECTORY, PROVISIONAL_DETAIL, FileEvidence, evidence_stem
from relay_store.evidence_s3 import S3Evidence
from relay_store.local import LocalStore
from relay_store.summary import summarise
from relay_worker import SdkWorker
from relay_worker.agent_files import _breaker
from relay_worker.run import _MonthWatch

if os.environ.get("RELAY_REQUIRE_AGENT") == "1":
    importlib.import_module("claude_agent_sdk")
else:
    pytest.importorskip("claude_agent_sdk")

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
BREAKING = "Try to break the accepted result"
STEPS = {
    "Add the reach function to the API notes.": "printf 'reach(start) lists every state reachable from start\\n' > src/api.txt",
    "Add the command-line entry notes.": "mkdir -p cli && printf 'relay-demo\\n' > cli/main.txt",
    "Describe the API and the command line together.": "mkdir -p docs && printf '# Guide\\n\\nCall reach with relay-demo.\\n' > docs/guide.md",
}
DONE = {
    "status": "candidate",
    "summary": "wrote the note",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
FOUND = {
    "probes": [
        {
            "command": "grep -c reach src/api.txt",
            "exit_status": 0,
            "finding": "nothing_found",
            "detail": "The word is there.",
        },
        {
            "command": "grep -q nothing-of-the-kind src/api.txt",
            "exit_status": 1,
            "finding": "broke",
            "detail": "No mention of the sink state.",
        },
    ]
}


def first_message(body: dict[str, Any]) -> str:
    return json.dumps(body["messages"][0])


def parts(body: dict[str, Any]) -> Any:
    asked = first_message(body)
    if BREAKING in asked:
        return agent_answers("ls && grep -c reach src/api.txt", FOUND)(body)
    for goal, command in STEPS.items():
        if goal in asked:
            return agent_answers(command, DONE)(body)
    return agent_answers("ls", DONE | {"status": "failed"})(body)


@pytest.fixture
def scripted(upstream: tuple[FakeUpstream, str]) -> Iterator[FakeUpstream]:
    fake, _ = upstream
    fake.requests.clear()
    fake.responder = parts
    yield fake
    fake.responder = None


def with_breaker(usd: str) -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        run["schema_version"] = "1.4"
        run["budget"]["breaker_model_usd"] = usd

    return edit


class LosesFinal(FileEvidence):
    """Takes the provisional record and drops every final write, as a store that goes away after
    the model call does."""

    def write(self, *args: Any, **kwargs: Any) -> None:
        raise StoreUnavailableError("the evidence store is unreachable")


class Down(FileEvidence):
    """Refuses every write, as a store that is unreachable does."""

    def write(self, *args: Any, **kwargs: Any) -> None:
        raise StoreUnavailableError("the evidence store is unreachable")

    def replace(self, *args: Any, **kwargs: Any) -> bool:
        raise StoreUnavailableError("the evidence store is unreachable")


class LandsThenFails(FileEvidence):
    """Keeps the provisional record and then reports an error, as a timed-out upload that landed.
    A write that names a version goes through."""

    def replace(self, *args: Any, **kwargs: Any) -> bool:
        landed = super().replace(*args, **kwargs)
        if args[4] is None:
            raise StoreUnavailableError("the evidence store timed out")
        return landed


FOREIGN = b'{"held_nanos": 400000000, "from": "another controller"}'


class OtherLandsFirst(FileEvidence):
    """Holds another controller's marker, and fails the call that was racing it."""

    def replace(self, *args: Any, **kwargs: Any) -> bool:
        if args[4] is None:
            super().write(args[0], args[1], args[2], FOREIGN)
            raise StoreUnavailableError("the evidence store timed out")
        return super().replace(*args, **kwargs)


class Taken(FileEvidence):
    """Has the attempt's object already, so a write that expects none is refused."""

    def replace(self, *args: Any, **kwargs: Any) -> bool:
        super().write(args[0], args[1], args[2], FOREIGN)
        return False


class RepliesTwice(FileEvidence):
    """Takes the marker, loses the reply, and refuses the retry, as a bucket does when a put that
    landed is sent again."""

    def replace(self, *args: Any, **kwargs: Any) -> bool:
        super().replace(*args, **kwargs)
        return super().replace(*args, **kwargs)


class Carrier:
    """One run, carried to the end of its breaker step by workers over the evidence store given."""

    def __init__(self, tmp_path: Path, gateway: Serving, usd: str, apart: bool = False) -> None:
        self.tmp_path, self.gateway, self.apart = tmp_path, gateway, apart
        self.store = LocalStore(tmp_path / "store")
        self.run_id = submit_slice_to(
            init_repo(tmp_path / "project"),
            self.store,
            self.store,
            with_breaker(usd),
            unfunded=True,
        )
        self.manifest = self.store.manifest(self.store.run(self.run_id).input_revision)
        self.evidence = FileEvidence(self.store.scratch)

    def carry(self, kind: type[FileEvidence] = FileEvidence) -> Any:
        def make(workspace: Workspace) -> Any:
            return _MonthWatch(self.worker(kind, workspace.commit_all), [])

        return carry(*seam(self.store), self.run_id, make, Ticking())

    def worker(self, kind: type[FileEvidence], commit: Callable[[Path, str], str]) -> SdkWorker:
        return SdkWorker(
            LocalSandbox(),
            self.gateway,
            commit,
            budget=self.manifest.budget,
            execution=self.manifest.execution,
            month_limit_usd=Decimal("50.00"),
            evidence_dir=self.tmp_path / "evidence"
            if self.apart
            else self.store.scratch.run_directory(self.run_id) / EVIDENCE_DIRECTORY,
            evidence=kind(self.store.scratch),
            clock=lambda: T0,
        )


def run_to_the_end(
    tmp_path: Path, gateway: Serving, usd: str
) -> tuple[LocalStore, str, Decimal, Any]:
    run = Carrier(tmp_path, gateway, usd)
    assert run.carry().state is RunState.PUBLISHING
    return run.store, run.run_id, run.manifest.budget.model_usd, run.evidence


def tools_of(body: dict[str, Any]) -> set[str]:
    return {tool["name"] for tool in body["tools"]}


def test_the_controller_runs_the_breaker_a_real_session_made_and_the_cheap_tier_pays_for_it(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    store, run_id, model_usd, evidence = run_to_the_end(tmp_path, gateway, "0.40")

    found = store.breaker(run_id)
    assert found is not None
    assert found.ended == "finished"
    assert [(p.finding, p.reproduced) for p in found.probes] == [
        (Finding.NOTHING_FOUND, None),
        (Finding.BROKE, None),
    ]
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert found.candidate == candidate.head
    assert show(store, run_id, f"{candidate.head}:src/api.txt").startswith("reach(start)")

    asked = [e for e in scripted.sent() if BREAKING in first_message(e["body"])]
    assert len(asked) == 2
    body = asked[0]["body"]
    assert body["model"] == "claude-haiku-5-5"
    assert not {"Write", "Edit"} & tools_of(body)
    assert {"Read", "Glob", "Grep", "Bash"} <= tools_of(body)
    first = first_message(body)
    assert "Files changed: cli/main.txt, docs/guide.md, src/api.txt" in first
    assert "- api-has-reach: grep -q reach src/api.txt" in first
    (shown,) = [t for t in body["tools"] if "StructuredOutput" in t["name"]]
    assert set(shown["input_schema"]["properties"]) == {"probes"}

    item = evidence.read_one(run_id, "breaker", "breaker-1")
    assert item is not None
    assert item.body is not None
    spent = json.loads(item.body)
    assert (spent["outcome"], spent["requests"], spent["refused"]) == ("probed", 2, 0)
    assert spent["ledger_nanos"] > 0
    cap = to_nanos(Decimal("0.40"))
    assert gateway.ledger.allowance(task_scope(run_id, "breaker")).limit == cap
    assert gateway.ledger.allowance(run_scope(run_id)).limit == to_nanos(model_usd) + cap
    assert gateway.ledger.allowance(task_scope(run_id, "breaker")).settled == spent["ledger_nanos"]


def test_a_budget_the_gateway_refuses_ends_the_step_as_capped_and_the_run_still_publishes(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    store, run_id, model_usd, evidence = run_to_the_end(tmp_path, gateway, "0.01")

    found = store.breaker(run_id)
    assert found is not None
    assert (found.ended, found.probes) == ("capped", ())
    item = evidence.read_one(run_id, "breaker", "breaker-1")
    assert item is not None
    assert item.body is not None
    spent = json.loads(item.body)
    assert (spent["outcome"], spent["refusal_scope"]) == (
        "out_of_funds",
        task_scope(run_id, "breaker"),
    )
    assert spent["refusal_limit_usd"] == "0.01"
    assert (spent["requests"], spent["ledger_nanos"]) == (0, 0)
    assert not [e for e in scripted.sent() if BREAKING in first_message(e["body"])]
    assert gateway.ledger.allowance(task_scope(run_id, "breaker")).limit == to_nanos(
        Decimal("0.01")
    )
    assert gateway.ledger.allowance(run_scope(run_id)).limit == to_nanos(model_usd) + to_nanos(
        Decimal("0.01")
    )


def write(path: Path, text: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "result.json").write_text(text, encoding="utf-8")


def test_a_probe_with_control_characters_and_a_long_detail_is_cleaned_and_cut(
    tmp_path: Path,
) -> None:
    write(
        tmp_path,
        json.dumps(
            {
                "probes": [
                    {
                        "command": "echo\x1b[31m hi\x00",
                        "finding": "stub_passes",
                        "detail": "x" * 5000,
                        "expected_line": "sink state missing",
                        "exit_status": 1,
                    },
                    {"command": "ls", "finding": "nothing_found"},
                ]
            }
        ),
    )
    first, second = _breaker(tmp_path).probes
    assert first.command == "echo[31m hi"
    assert len(first.detail) == 600
    assert second.detail == ""
    assert (first.expected_line, second.expected_line) == ("sink state missing", None)


@pytest.mark.parametrize(
    "text",
    [
        '{"probes": [{"command": "ls", "finding": "scary"}]}',
        '{"probes": [{"command": "", "finding": "broke"}]}',
        '{"probes": [{"command": "ls", "finding": "broke", "reproduced": true}]}',
        '{"probes": "none"}',
        "[]",
    ],
)
def test_a_report_that_is_not_probes_is_a_crash_of_the_attempt(tmp_path: Path, text: str) -> None:
    write(tmp_path, text)
    with pytest.raises(WorkerCrashError, match="the agent's probes are invalid"):
        _breaker(tmp_path)


def breaker_assignment(run_id: str, number: int, tree: Path) -> Assignment:
    task = Task(
        id="breaker",
        kind=TaskKind.CODE,
        environment="shell@project",
        goal="Try to break the accepted result.",
        writable_paths=("**",),
        model_budget_usd=Decimal("0.40"),
        route_policy="small-code@1",
        acceptance_checks=("api-has-reach",),
    )
    (tree / "src").mkdir(parents=True, exist_ok=True)
    (tree / "src/api.txt").write_text("reach\n")
    return Assignment(
        run_id=run_id,
        task=task,
        route_policy="small-code@1",
        rung=0,
        attempt_id=f"breaker-{number}",
        number=number,
        base_commit="b" * 40,
        tree=tree,
        brief="Describe reach.",
        showing="Files changed: src/api.txt",
    )


def test_an_ordinary_attempt_keeps_the_run_limit_after_the_breaker_and_a_second_breaker_shares_the_cap(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    store, run_id, model_usd, evidence = run_to_the_end(tmp_path, gateway, "0.40")
    manifest = store.manifest(store.run(run_id).input_revision)
    cap = to_nanos(Decimal("0.40"))
    scope = task_scope(run_id, "breaker")
    first = gateway.ledger.allowance(scope).settled

    seen: dict[str, int] = {}

    def behave(tree: Path, out: Path) -> int | None:
        seen["run"] = gateway.ledger.allowance(run_scope(run_id)).limit
        return 1

    ordinary = SdkWorker(
        ScriptedSandbox(behave),
        gateway,
        lambda tree, message: "c" * 40,
        budget=manifest.budget,
        execution=manifest.execution,
        month_limit_usd=Decimal("50.00"),
        evidence_dir=tmp_path / "evidence",
        clock=lambda: T0,
    )
    task = manifest.tasks[0]
    given = Assignment(
        run_id=run_id,
        task=task,
        route_policy=task.route_policy,
        rung=0,
        attempt_id="api-9",
        number=9,
        base_commit="b" * 40,
        tree=tmp_path / "ordinary",
        brief="Describe reach.",
    )
    given.tree.mkdir()
    with pytest.raises(WorkerCrashError):
        ordinary.work(given)
    assert seen["run"] == to_nanos(model_usd)

    breaker = SdkWorker(
        LocalSandbox(),
        gateway,
        lambda tree, message: "c" * 40,
        budget=manifest.budget,
        execution=manifest.execution,
        month_limit_usd=Decimal("50.00"),
        evidence_dir=tmp_path / "evidence",
        evidence=evidence,
        clock=lambda: T0,
    )
    breaker.break_result(breaker_assignment(run_id, 2, tmp_path / "second"))
    item = evidence.read_one(run_id, "breaker", "breaker-2")
    assert item is not None
    assert item.body is not None
    second = json.loads(item.body)
    after = gateway.ledger.allowance(scope)
    assert second["ledger_nanos"] > 0
    assert after.settled == first + second["ledger_nanos"]
    assert after.limit == cap
    assert gateway.ledger.allowance(run_scope(run_id)).limit == to_nanos(model_usd) + cap


def asked_of(scripted: FakeUpstream) -> int:
    return len([e for e in scripted.sent() if BREAKING in first_message(e["body"])])


def test_a_final_evidence_write_that_fails_after_the_call_still_counts_the_budget_on_restart(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40", apart=True)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(
            Breaking, "_reproduced", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt)
        )
        with pytest.raises(KeyboardInterrupt):
            run.carry(LosesFinal)
    assert run.store.breaker(run.run_id) is None
    assert run.carry(LosesFinal).state is RunState.PUBLISHING

    assert asked_of(scripted) == 2
    found = run.store.breaker(run.run_id)
    assert found is not None
    assert (found.ended, found.spent_usd, found.spent_up_to) == ("unfinished", Decimal("0.4"), True)
    held = run.evidence.read_one(run.run_id, "breaker", "breaker-1")
    assert held is not None
    assert held.body is not None
    assert json.loads(held.body)["held_nanos"] == to_nanos(Decimal("0.40"))
    assert summarise(run.store, run.evidence, run.run_id).settled_usd == Decimal("0.4")


def test_a_store_that_is_down_never_lets_the_model_be_called_and_the_step_waits(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    for _ in range(2):
        with pytest.raises(RetryError):
            run.carry(Down)
    assert asked_of(scripted) == 0
    assert run.store.breaker(run.run_id) is None


def test_a_marker_that_landed_on_a_failed_upload_does_not_use_up_the_budget(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    with pytest.raises(RetryError):
        run.carry(LandsThenFails)
    assert asked_of(scripted) == 0
    idle = run.evidence.read_one(run.run_id, "breaker", "breaker-1")
    assert idle is not None
    assert idle.body is not None
    assert (json.loads(idle.body)["held_nanos"], json.loads(idle.body)["outcome"]) == (
        0,
        "not_started",
    )

    assert run.carry().state is RunState.PUBLISHING
    assert asked_of(scripted) == 2
    found = run.store.breaker(run.run_id)
    assert found is not None
    assert (found.ended, found.spent_up_to) == ("finished", False)
    assert 0 < found.spent_usd < Decimal("0.4")


def test_a_breaker_with_no_evidence_store_is_refused_before_any_model_call(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    worker = run.worker(FileEvidence, lambda tree, message: "c" * 40)
    worker._store = None
    with pytest.raises(WorkerCrashError):
        worker.break_result(breaker_assignment(run.run_id, 1, tmp_path / "first"))
    assert asked_of(scripted) == 0


def test_markers_undone_before_any_call_do_not_count_as_failed_attempts(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    for _ in range(run.manifest.execution.max_infrastructure_retries + 2):
        with pytest.raises(RetryError):
            run.carry(LandsThenFails)
    assert asked_of(scripted) == 0
    assert run.carry().state is RunState.PUBLISHING
    found = run.store.breaker(run.run_id)
    assert found is not None
    assert (found.ended, asked_of(scripted)) == ("finished", 2)


def test_another_controllers_marker_is_not_undone_when_this_call_fails(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    worker = run.worker(OtherLandsFirst, lambda tree, message: "c" * 40)
    with pytest.raises(OutageError):
        worker.break_result(breaker_assignment(run.run_id, 1, tmp_path / "first"))
    held = run.evidence.read_one(run.run_id, "breaker", "breaker-1")
    assert held is not None
    assert held.body == FOREIGN
    assert asked_of(scripted) == 0


def test_an_attempt_another_writer_already_holds_is_refused_and_left_as_it_was(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    worker = run.worker(Taken, lambda tree, message: "c" * 40)
    with pytest.raises(AttemptHeldError):
        worker.break_result(breaker_assignment(run.run_id, 1, tmp_path / "first"))
    held = run.evidence.read_one(run.run_id, "breaker", "breaker-1")
    assert held is not None
    assert held.body == FOREIGN
    assert asked_of(scripted) == 0


def test_a_marker_that_stored_but_whose_local_file_cannot_be_written_does_not_use_up_the_budget(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    worker = run.worker(FileEvidence, lambda tree, message: "c" * 40)
    stem = evidence_stem(worker._evidence, run.run_id, "breaker", "breaker-1")
    stem.parent.mkdir(parents=True)
    (stem.parent / f"{stem.name}.json.tmp").mkdir()
    with pytest.raises(OSError, match="Is a directory"):
        worker.break_result(breaker_assignment(run.run_id, 1, tmp_path / "first"))
    assert asked_of(scripted) == 0
    idle = run.evidence.read_one(run.run_id, "breaker", "breaker-1")
    assert idle is not None
    assert idle.body is not None
    assert (json.loads(idle.body)["held_nanos"], json.loads(idle.body)["outcome"]) == (
        0,
        "not_started",
    )


def test_a_marker_this_worker_stored_is_not_refused_when_its_retry_is_told_it_exists(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    assert run.carry(RepliesTwice).state is RunState.PUBLISHING
    assert asked_of(scripted) == 2
    found = run.store.breaker(run.run_id)
    assert found is not None
    assert found.ended == "finished"


def test_a_marker_lost_in_a_reply_on_s3_is_accepted_and_the_model_is_called_once(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path, evidence_s3: S3Evidence
) -> None:
    sent: list[bool] = []

    def lose_the_reply(http_response: Any, **_: Any) -> None:
        if "/evidence/" in http_response.url and not sent:
            sent.append(True)
            raise ReadTimeoutError(endpoint_url=http_response.url)

    evidence_s3.client.meta.events.register("after-call.s3.PutObject", lose_the_reply)
    run = Carrier(tmp_path, gateway, "0.40")
    worker = run.worker(FileEvidence, lambda tree, message: "c" * 40)
    worker._store = evidence_s3
    worker.break_result(breaker_assignment(run.run_id, 1, tmp_path / "first"))
    assert sent == [True]
    assert asked_of(scripted) == 2
    stored = evidence_s3.read_one(run.run_id, "breaker", "breaker-1")
    assert stored is not None
    assert stored.body is not None
    assert json.loads(stored.body)["outcome"] != "crashed"


def test_a_damaged_breaker_marker_counts_the_whole_budget_in_the_summary_before_and_after_the_record(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40", apart=True)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(
            Breaking, "_reproduced", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt)
        )
        with pytest.raises(KeyboardInterrupt):
            run.carry(LosesFinal)
    run.evidence.write(run.run_id, "breaker", "breaker-1", b"{")
    assert run.store.breaker(run.run_id) is None
    before = summarise(run.store, run.evidence, run.run_id).settled_usd

    assert run.carry(LosesFinal).state is RunState.PUBLISHING
    found = run.store.breaker(run.run_id)
    assert found is not None
    after = summarise(run.store, run.evidence, run.run_id).settled_usd
    assert (before, after, found.spent_usd) == (Decimal("0.4"),) * 3


def test_a_second_worker_sending_the_same_assignment_is_refused_and_the_model_is_called_once(
    scripted: FakeUpstream, gateway: Serving, tmp_path: Path
) -> None:
    run = Carrier(tmp_path, gateway, "0.40")
    first = run.worker(FileEvidence, lambda tree, message: "c" * 40)
    second = run.worker(FileEvidence, lambda tree, message: "c" * 40)
    assignment = breaker_assignment(run.run_id, 1, tmp_path / "first")
    facts = {
        "outcome": "crashed",
        "detail": PROVISIONAL_DETAIL,
        "log": str(first._evidence.parent / "breaker.log"),
        "month": "2026-11",
        "drained": False,
        "held_nanos": to_nanos(Decimal("0.40")),
        "held_usd": "0.4",
    }
    route = first._routes[assignment.route_policy]
    marker = first._encode(assignment, route, {**facts, "marker": "first"})
    first._mark(assignment, route, facts, marker, "first")
    assert first._encode(assignment, route, {**facts, "marker": "second"}) != marker

    with pytest.raises(AttemptHeldError):
        second.break_result(breaker_assignment(run.run_id, 1, tmp_path / "second"))
    assert asked_of(scripted) == 0
    held = run.evidence.read_one(run.run_id, "breaker", "breaker-1")
    assert held is not None
    assert held.body == marker
