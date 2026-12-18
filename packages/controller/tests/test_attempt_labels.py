"""Each attempt's containers carry its label: what docker is asked on create, on removal, and
what a cancel and the periodic sweep do with them."""

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from control_support import Playing, ask, attempt_states, go, task_states
from question_support import Ticking
from slice_support import GOOD, Submit

from relay_controller import attempt_cancel, container, orphans
from relay_controller.checks import LOCAL
from relay_controller.container import DockerSandbox, SandboxError
from relay_controller.container_start import Finished
from relay_controller.orphans import Swept, remove_attempt, sweep
from relay_controller.sandbox_labels import (
    INSTANCE,
    STORE,
    attempt_key,
    attempting,
    label_options,
    live_attempts,
)
from relay_domain.acceptance import CheckOutcome
from relay_domain.control import Wanted
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore

MINE = "a" * 16
HERE = "1" * 32
LABELS = {STORE: MINE, INSTANCE: HERE}
BASE = [f"relay.store={MINE}", f"relay.instance={HERE}"]


class Engine:
    """A stand-in for docker that holds the containers it was asked to create, answers a listing
    by label filter, and records every call."""

    def __init__(self) -> None:
        self.held: dict[str, list[str]] = {}
        self.calls: list[tuple[str, ...]] = []
        self.gone: dict[str, threading.Event] = {}

    def add(self, name: str, *labels: str) -> None:
        self.held[name] = [*labels, "relay.sandbox=1"]
        self.gone[name] = threading.Event()

    def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        self.calls.append(args)
        if args[0] == "create":
            name = args[args.index("--name") + 1]
            self.add(name, *[a for i, a in enumerate(args[:-1]) if args[i - 1 : i] == ("--label",)])
            return name
        if args[0] == "ps" and "--format" in args:
            return "\n".join(
                f"{n}\tcreated\t{MINE}\t{HERE}\t"
                + "".join(a[14:] for a in labels if a.startswith("relay.attempt="))
                for n, labels in self.held.items()
            )
        if args[:2] == ("network", "ls"):
            return ""
        if args[0] == "ps":
            wanted = [args[i + 1] for i, a in enumerate(args) if a == "--filter"]
            found = [n for n, labels in self.held.items() if all(w[6:] in labels for w in wanted)]
            return "\n".join(found)
        if args[:3] == ("rm", "--force", "--volumes"):
            if args[-1] in self.held:
                del self.held[args[-1]]
                self.gone[args[-1]].set()
                return args[-1]
            return ""
        return ""

    def start(self, name: str, timeout: float, log: Path, limit: int, **kept: Any) -> Finished:
        if not self.gone[name].wait(30):
            raise AssertionError(f"{name} was never removed")
        return Finished(137)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Engine:
    found = Engine()
    monkeypatch.setattr(container, "docker", found)
    monkeypatch.setattr(orphans, "docker", found)
    monkeypatch.setattr(container, "start", found.start)
    monkeypatch.setattr(attempt_cancel, "POLL_SECONDS", 0.01)
    return found


def launch(sandbox: DockerSandbox, tmp_path: Path) -> Finished:
    return sandbox._launch(["true"], [], {}, "none", 60, tmp_path / "log")


def test_a_container_created_in_an_attempt_carries_its_label(engine: Engine) -> None:
    key = attempt_key("run-1", "api-1")
    sandbox = DockerSandbox("image", labels=LABELS)
    with attempting(key):
        sandbox._create("relay-run-x", ["true"], [], {}, "none", [])
    (create,) = [call for call in engine.calls if call[0] == "create"]
    given = [create[i + 1] for i, a in enumerate(create) if a == "--label"]
    assert given == [*BASE, f"relay.attempt={key}", "relay.sandbox=1"]
    assert key == "run-1/api-1"


def test_a_container_created_outside_an_attempt_has_no_attempt_label(engine: Engine) -> None:
    DockerSandbox("image", labels=LABELS)._create("relay-run-x", ["true"], [], {}, "none", [])
    (create,) = [call for call in engine.calls if call[0] == "create"]
    assert not any(a.startswith("relay.attempt") for a in create)
    assert label_options(None) == ["--label", "relay.sandbox=1"]


def test_an_attempt_is_live_only_while_its_block_runs() -> None:
    assert live_attempts() == frozenset()
    with attempting("r/a-1"), attempting("r/a-1"):
        assert live_attempts() == {"r/a-1"}
    assert live_attempts() == frozenset()


def test_removing_an_attempt_lists_by_its_label_and_removes_by_id(engine: Engine) -> None:
    engine.add("c1", "relay.attempt=r/a-1")
    engine.add("c2", "relay.attempt=r/a-2")
    assert remove_attempt("r/a-1") == 1
    assert engine.calls == [
        (
            "ps",
            "--all",
            "--quiet",
            "--filter",
            "label=relay.sandbox=1",
            "--filter",
            "label=relay.attempt=r/a-1",
        ),
        ("rm", "--force", "--volumes", "c1"),
    ]
    assert list(engine.held) == ["c2"]


def test_removing_an_attempt_with_no_key_is_refused_before_docker_is_asked(
    engine: Engine,
) -> None:
    with pytest.raises(ValueError, match="attempt key"):
        remove_attempt("")
    assert engine.calls == []


def test_a_cancel_removes_the_containers_of_that_attempt_and_its_run_returns(
    engine: Engine, tmp_path: Path
) -> None:
    sandbox = DockerSandbox("image", labels=LABELS)
    keys = ["r/a-1", "r/b-1"]
    results: dict[str, Finished] = {}

    def attempt(key: str) -> None:
        with attempting(key):
            results[key] = launch(sandbox, tmp_path / key.replace("/", "-"))

    threads = [threading.Thread(target=attempt, args=(key,)) for key in keys]
    for thread in threads:
        thread.start()
    while sum(1 for call in engine.calls if call[0] == "create") < 2:
        threading.Event().wait(0.01)
    with attempt_cancel.ending_on_cancel(lambda: True, lambda: remove_attempt(keys[0])):
        threads[0].join(30)
    assert not threads[0].is_alive()
    assert threads[1].is_alive()
    (left,) = engine.held
    assert f"relay.attempt={keys[1]}" in engine.held[left]
    engine.gone[left].set()
    threads[1].join(30)
    assert set(results) == set(keys)


def test_a_sweep_leaves_the_created_container_of_a_live_attempt(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = {
        "live": f"live\tcreated\t{MINE}\t{HERE}\tr/a-1",
        "stale": f"stale\tcreated\t{MINE}\t{HERE}\tr/a-0",
        "plain": f"plain\tcreated\t{MINE}\t{HERE}\t",
    }
    removed: list[str] = []

    def docker(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "ps":
            return "\n".join(rows.values())
        if args[:2] == ("network", "ls"):
            return ""
        removed.append(args[-1])
        return args[-1]

    monkeypatch.setattr(orphans, "docker", docker)
    with attempting("r/a-1"):
        assert sweep(MINE, HERE, all_states=False) == Swept(2, 0, 0)
    assert removed == ["stale", "plain"]
    removed.clear()
    assert sweep(MINE, HERE, all_states=False) == Swept(3, 0, 0)


class Held(Playing):
    """A worker whose attempt waits in a sandbox, as the real one does, until the sandbox call
    is cut."""

    def __init__(
        self,
        *args: Any,
        sandbox: DockerSandbox,
        engine: Engine,
        store: LocalStore,
        clock: Ticking,
    ) -> None:
        super().__init__(*args)
        self.sandbox, self.engine, self.store, self.clock = sandbox, engine, store, clock

    def work(self, assignment: Any) -> Any:
        self.seen.append(assignment.attempt_id)
        key = attempt_key(assignment.run_id, assignment.attempt_id)
        self.engine.add("bystander", "relay.attempt=other/x-1")
        with attempting(key):
            ask(self.store, assignment.run_id, Wanted.CANCELLED, self.clock)
            launch(self.sandbox, assignment.tree.parent)
        raise SandboxError("the container was removed")


def test_the_owner_cancelling_a_run_removes_the_attempts_containers_and_ends_it(
    store: LocalStore, submit_slice: Submit, engine: Engine
) -> None:
    run_id, clock = submit_slice(), Ticking()
    seen: list[str] = []

    def make(workspace: Any) -> Any:
        return Held(
            GOOD,
            workspace,
            seen,
            {},
            sandbox=DockerSandbox("image", labels=LABELS),
            engine=engine,
            store=store,
            clock=clock,
        )

    run = go(store, run_id, clock, make)

    assert run.state is RunState.CANCELLED
    assert attempt_states(store, run_id) == [AttemptState.CANCELLED]
    assert set(task_states(store, run_id).values()) == {TaskState.CANCELLED}
    assert list(engine.held) == ["bystander"]
    assert seen == ["api-1"]
    (attempt,) = store.attempts(run_id, "api")
    assert "the container was removed" in attempt.detail


class Boxed:
    """Runs its first check in a sandbox container, as the container runner does, and the rest
    locally. `during` is called while that container is held."""

    isolated = False

    def __init__(self, engine: Engine, during: Callable[[], None] | None) -> None:
        self.engine, self.during, self.runs = engine, during, 0

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        self.runs += 1
        if self.runs > 1:
            return LOCAL.execute(definition, tree, log)
        engine = self.engine

        def held(name: str, *rest: Any, **kept: Any) -> Finished:
            assert self.during is not None
            self.during()
            return Finished(0)

        sandbox = DockerSandbox("image", labels=LABELS)
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(container, "start", engine.start if self.during is None else held)
            finished = launch(sandbox, log.parent)
        log.write_text("")
        return CheckOutcome.PASSED, finished.status, ""


def test_a_check_container_made_during_verify_carries_the_label_and_survives_a_sweep(
    store: LocalStore, submit_slice: Submit, engine: Engine
) -> None:
    run_id, clock = submit_slice(), Ticking()
    survived: list[bool] = []

    def sweeping() -> None:
        (name,) = engine.held
        assert f"relay.attempt={run_id}/api-1" in engine.held[name]
        sweep(MINE, HERE, all_states=False)
        survived.append(name in engine.held)

    go(store, run_id, clock, runner=Boxed(engine, sweeping))
    assert survived == [True]


def test_a_cancel_during_the_checks_removes_the_check_container(
    store: LocalStore, submit_slice: Submit, engine: Engine
) -> None:
    run_id, clock = submit_slice(), Ticking()
    asked: list[str] = []

    class Cancelling(Boxed):
        def execute(self, definition: Any, tree: Path, log: Path) -> Any:
            if not asked:
                asked.append("yes")
                ask(store, run_id, Wanted.CANCELLED, clock)
            return super().execute(definition, tree, log)

    run = go(store, run_id, clock, runner=Cancelling(engine, None))
    assert run.state is RunState.CANCELLED
    assert not engine.held
