"""A container past its scratch limit fails its own task on every path that starts one."""

import os
from datetime import timedelta
from pathlib import Path

import pytest
from disk_support import Disk
from disk_support import install as install_disk
from host_cut_support import Cut, plain
from kept_support import scene
from lean_support import lean
from scratch_support import MIB, Engine, write
from scratch_support import engine as engine
from slice_support import GOOD as SLICE
from slice_support import altered

from relay_controller import (
    container,
    deps_build,
    prove_lean,
    sandbox_usage,
    scratch_watch,
    vet_main,
)
from relay_controller.check_result import SCRATCH_OVER, Executed, Fault, is_sandbox_failure
from relay_controller.container import (
    DockerSandbox,
    Mount,
    OverfilledError,
    RefusedError,
    SetupError,
    SetupOutageError,
    SetupOverfilledError,
)
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.crashes import MAX_DISK_HOLDS, DiskFullError, is_outage, unattributed
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import Chosen, DependencyError, DependencyOutageError, Step
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Ended, Plan, shared_steps
from relay_controller.prove_classify import Kind, classify
from relay_controller.sandbox_cpu import CGROUP_PARENT
from relay_controller.sandbox_tree import Limits
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.states import TaskState
from relay_domain.tasks import CheckRecord

GOOD = "export=ok\nkind=ok\nstatement=ok\ndeclarations=ok\naxioms=ok\nkernel=ok\n"
SCRIPT = altered(api=(SLICE.tasks["api"][0],) * (MAX_DISK_HOLDS + 2))
REACHED = "it wrote over 2 MiB to {} (3 MiB reached)"


def sandbox(**options: object) -> DockerSandbox:
    return DockerSandbox("image", max_bytes=MIB, max_entries=10, **options)  # type: ignore[arg-type]


def command() -> CheckDefinition:
    return CheckDefinition(
        id="fill",
        adapter="command",
        version=1,
        environment="shell@project",
        argv=("sh", "-c", "fill"),
        timeout_seconds=60,
    )


def filling(target: str) -> object:
    def behaviour(mounts: dict[str, Path], argv: list[str]) -> None:
        if "command -v" not in str(argv) and "resolve" not in str(argv):
            write(mounts[target], 3 * MIB)

    return behaviour


def tree_at(root: Path) -> Path:
    found = root / "tree"
    found.mkdir()
    (found / "kept").write_text("kept")
    return found


def session(tmp_path: Path, box: DockerSandbox, tree: Path) -> None:
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    box.run(
        ["agent"],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=tmp_path / "log",
    )


@pytest.mark.parametrize("target", ["/work", "/relay/out"])
def test_an_agent_session_past_the_limit_is_refused_and_leaves_the_tree(
    engine: Engine, tmp_path: Path, target: str
) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts[target], 3 * MIB)
    tree = tree_at(tmp_path)
    with pytest.raises(OverfilledError) as caught:
        session(tmp_path, sandbox(), tree)
    assert str(caught.value) == f"{SCRATCH_OVER}: {REACHED.format(target)}"
    assert isinstance(caught.value, RefusedError)
    assert not is_outage(caught.value)
    assert [path.name for path in tree.iterdir()] == ["kept"]


def test_a_container_still_writing_is_killed_while_it_runs(engine: Engine, tmp_path: Path) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts["/work"], 3 * MIB)
    engine.stays = True
    finished = sandbox().run_in_place(
        ["fill"], tree_at(tmp_path), env={}, timeout_seconds=60, log=tmp_path / "log"
    )
    assert finished.status == 137
    assert finished.overfilled == REACHED.format("/work")


def test_a_container_under_the_limit_is_left_alone(engine: Engine, tmp_path: Path) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts["/work"], MIB)
    finished = sandbox().run_in_place(
        ["fill"], tree_at(tmp_path), env={}, timeout_seconds=60, log=tmp_path / "log"
    )
    assert (finished.status, finished.overfilled, finished.crowded) == (0, "", "")


def test_a_command_check_past_the_limit_fails_the_candidate_with_the_size(
    engine: Engine, tmp_path: Path
) -> None:
    engine.behaviour = lambda mounts, argv: (
        write(mounts["/work"], 3 * MIB) if "fill" in argv else None
    )
    runner = ContainerRunner(Sandboxes(sandbox()))
    executed = runner.execute(command(), tree_at(tmp_path), tmp_path / "log")
    assert executed == Executed(
        CheckOutcome.FAILED, 0, f"{SCRATCH_OVER}: {REACHED.format('/work')}"
    )
    verdict = classify(command(), executed, "", b"")
    assert verdict.kind is Kind.WRONG_REASON
    assert verdict.reason == executed.detail


def test_a_setup_past_the_limit_fails_the_check_that_ran_it(engine: Engine, tmp_path: Path) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts["/work"], 3 * MIB)
    with pytest.raises(SetupOverfilledError, match="over the scratch limit during setup") as caught:
        sandbox(setup=("fill",)).set_up(tree_at(tmp_path))
    assert isinstance(caught.value, SetupError)
    assert not isinstance(caught.value, SetupOutageError)
    runner = ContainerRunner(Sandboxes(sandbox(setup=("fill",))))
    tree = tmp_path / "other"
    tree.mkdir()
    executed = runner.execute(command(), tree, tmp_path / "check.log")
    assert (executed.outcome, executed.fault) == (CheckOutcome.FAILED, None)
    assert classify(command(), executed, "", b"").kind is Kind.WRONG_REASON


def test_a_short_disk_is_the_machines_failure_and_not_the_tasks(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_disk(monkeypatch, tmp_path / "data", Disk(0.001, everywhere=True))
    monkeypatch.setattr(scratch_watch, "DISK_RESERVE", 2 << 30)
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    engine.stays = True
    runner = ContainerRunner(Sandboxes(sandbox()))
    with pytest.raises(DiskFullError, match="no space left on device"):
        runner.execute(command(), tree_at(tmp_path), tmp_path / "log")


def test_a_dependency_step_keeps_its_own_limits(engine: Engine, tmp_path: Path) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts["/relay/out"], 3 * MIB)
    out = tmp_path / "out"
    out.mkdir()
    finished = sandbox().run_step(
        ["fetch"],
        [Mount(out, "/relay/out", True)],
        {},
        "none",
        60,
        tmp_path / "log",
        scratch_watch.Watched({out.resolve(): Limits(8 * MIB, 10)}, 0),
    )
    assert finished.overfilled == ""


def proof(tmp_path: Path) -> tuple[Plan, list[CheckDefinition], Path, Path, dict[str, Path]]:
    tree = tmp_path / "tree"
    (tree / "Proofs").mkdir(parents=True)
    (tree / "Proofs/A.lean").write_text("theorem t : True := trivial\n")
    trusted = tmp_path / "Trusted.lean"
    trusted.write_text("theorem t : True := by\n  sorry\n")
    checks = [
        lean("lean_build", 600),
        lean("lean_challenge", 700),
        lean("lean_axioms", 800, allowed_axioms=["propext"]),
        lean("lean_recheck", 900),
    ]
    plan = shared_steps(checks)
    assert plan is not None
    return plan, checks, tree, trusted, {item.id: tmp_path / f"{item.id}.log" for item in checks}


@pytest.mark.parametrize("step", ["trust", "build", "verify"])
def test_a_lean_step_past_the_limit_is_a_failure_that_says_so(
    engine: Engine, tmp_path: Path, step: str
) -> None:
    def behaviour(mounts: dict[str, Path], argv: list[str]) -> None:
        out = mounts["/relay/out"]
        if "trust" in argv:
            (out / "targets.json").write_text('[["t"]]')
            (out / "oleans").mkdir()
        elif "build" in argv:
            (out / "proof.export").write_bytes(b"{}\n")
        else:
            (out / "verdict.txt").write_text(GOOD)
        if step in argv:
            write(mounts["/work"], 3 * MIB)

    engine.behaviour = behaviour
    plan, checks, tree, trusted, logs = proof(tmp_path)
    found = LeanContainers(sandbox()).run(plan, checks, tree, trusted, logs)
    said = REACHED.format("/work")
    assert not any(is_sandbox_failure(item.detail) for item in found.values())
    assert all(item.fault is not Fault.SANDBOX for item in found.values())
    if step == "trust":
        build = found["lean-build"]
        assert build.outcome is CheckOutcome.ENVIRONMENT_ERROR
        assert build.detail == f"the trusted build was {SCRATCH_OVER}: {said}"
    elif step == "build":
        build = found["lean-build"]
        assert build.outcome is CheckOutcome.FAILED
        assert build.detail.startswith(f"the build was {SCRATCH_OVER}: {said}")
        record = _record(checks[0], build)
        verdict = prove_lean._verdict(checks[0], record, False, False)
        assert verdict.kind is Kind.WRONG_REASON
        assert said in verdict.reason
    else:
        for check_id in ("lean-challenge", "lean-axioms", "lean-recheck"):
            assert found[check_id].outcome is CheckOutcome.FAILED
            assert found[check_id].detail == f"the verification was {SCRATCH_OVER}: {said}"


def test_a_statement_evaluation_past_the_limit_says_so(engine: Engine, tmp_path: Path) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts["/work"], 3 * MIB)

    class One(Sandboxes):
        def get(self, name: str) -> DockerSandbox:
            return sandbox()

    step = vet_main._evaluator(One())(proof(tmp_path)[0], "theorem t : True := by sorry\n").step
    assert step.ended is Ended.FAILED
    assert step.detail == f"{SCRATCH_OVER}: {REACHED.format('/work')}"


def _record(item: CheckDefinition, done: Executed) -> CheckRecord:
    return CheckRecord(
        check_id=item.id,
        version=item.version,
        adapter=item.adapter,
        outcome=done.outcome,
        commit="a" * 40,
        argv=item.argv,
        exit_status=done.status,
        detail=done.detail,
    )


def install_step(engine: Engine, tmp_path: Path) -> tuple[Finished, str]:
    out = tmp_path / "out"
    out.mkdir()
    builder = deps_build.Builder(sandbox(), PYTHON)
    return builder._run(
        "the install",
        Step(("install",)),
        [Mount(out, "/relay/out", True)],
        "none",
        60,
        limits=(out, MIB, 10),
    )


def test_an_install_that_ended_over_its_cap_is_left_to_the_check_that_names_it(
    engine: Engine, tmp_path: Path
) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts["/relay/out"], 3 * MIB)
    finished, _ = install_step(engine, tmp_path)
    assert finished.status == 0
    assert finished.overfilled


def test_an_install_killed_over_its_cap_says_why(engine: Engine, tmp_path: Path) -> None:
    engine.behaviour = lambda mounts, argv: write(mounts["/relay/out"], 3 * MIB)
    engine.stays = True
    with pytest.raises(DependencyError, match="the install was stopped: it wrote over 1 MiB"):
        install_step(engine, tmp_path)


def test_the_engine_fixture_takes_the_disk_reserve_away(engine: Engine, tmp_path: Path) -> None:
    assert scratch_watch.Watched({}).reserve == 0


def test_a_disk_short_for_no_known_reason_never_counts_against_the_task(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_disk(monkeypatch, tmp_path / "data", Disk(0.001, everywhere=True))
    monkeypatch.setattr(scratch_watch, "DISK_RESERVE", 2 << 30)
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    engine.stays = True
    run = scene(tmp_path, retries=0)
    runner = ContainerRunner(Sandboxes(sandbox()))
    for _ in range(MAX_DISK_HOLDS + 2):
        run.clock.wait(timedelta(hours=1))
        with pytest.raises(DiskFullError) as caught:
            run.carry(SCRIPT, plain(Cut()), runner=runner, enduring=True)
        assert unattributed(caught.value)
    task = run.task()
    assert (task.state, task.disk_holds, task.infrastructure_retries) == (TaskState.READY, 0, 0)


def test_a_launched_container_is_followed_to_its_cgroup(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = "a" * 64
    cgroup = tmp_path / "cgroup" / "system.slice" / f"docker-{found}.scope"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.procs").write_text("7\n")
    descriptors = tmp_path / "proc" / "7" / "fd"
    descriptors.mkdir(parents=True)
    monkeypatch.delenv(CGROUP_PARENT, raising=False)
    monkeypatch.setattr(sandbox_usage, "CGROUP_ROOT", tmp_path / "cgroup")
    monkeypatch.setattr(scratch_watch, "PROC", tmp_path / "proc")
    monkeypatch.setattr(os, "readlink", lambda path, **kwargs: "/work/gone (deleted)")

    class Named(Engine):
        def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
            if args[:3] == ("inspect", "--format", "{{.Id}}"):
                return found
            return super().__call__(*args, check=check, timeout=timeout)

    named = Named()
    monkeypatch.setattr(container, "docker", named)
    monkeypatch.setattr(container, "start", named.start)
    held = os.open(tmp_path / "gone", os.O_RDWR | os.O_CREAT)
    try:
        os.write(held, b"x" * (3 * MIB))
        (tmp_path / "gone").unlink()
        (descriptors / "3").symlink_to(f"/dev/fd/{held}")
        named.stays = True
        finished = sandbox().run_in_place(
            ["fill"], tree_at(tmp_path), env={}, timeout_seconds=60, log=tmp_path / "log"
        )
    finally:
        os.close(held)
    assert finished.overfilled == REACHED.format("/work")


@pytest.mark.parametrize("unknown", [True, False])
def test_a_dependency_step_on_a_short_disk_keeps_the_finding(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unknown: bool
) -> None:
    def crowded(*args: object, **kwargs: object) -> Finished:
        return Finished(137, crowded="the disk had under 1 MiB free", unattributed=unknown)

    monkeypatch.setattr(DockerSandbox, "run_step", crowded)
    with pytest.raises(DependencyOutageError) as caught:
        install_step(engine, tmp_path)
    assert unattributed(caught.value) is unknown


@pytest.mark.parametrize(
    ("size", "over", "said"),
    [
        (deps_build.EXPORT_BYTES + 1, "", "the list is over 64 MiB"),
        (10, "it wrote over 64 MiB", "it wrote over 64 MiB"),
    ],
)
def test_an_exported_list_over_its_cap_is_not_read(
    monkeypatch: pytest.MonkeyPatch, size: int, over: str, said: str
) -> None:
    def exported(self: object, phase: str, step: object, mounts: list[Mount], *args: object,
                 **kwargs: object) -> tuple[Finished, str]:  # fmt: skip
        with (mounts[0].source / "requirements.txt").open("wb") as handle:
            handle.truncate(size)
        return Finished(0, overfilled=over), ""

    monkeypatch.setattr(deps_build.Builder, "_run", exported)
    builder = deps_build.Builder(sandbox(), PYTHON)
    chosen = Chosen("uv.lock", export=Step(("export",)))
    with pytest.raises(DependencyError, match=said):
        builder.resolved(chosen)
