"""LeanContainers against a scripted sandbox and no Docker: how each step ends."""

from pathlib import Path
from typing import Any

import pytest
from lean_fake import (
    GOOD,
    FakeSandbox,
    Script,
    built,
    make_plan,
    make_tree,
    make_trusted,
)
from lean_support import lean

from relay_controller.check_result import limit_line
from relay_controller.container import RefusedError, SandboxError
from relay_controller.container_start import Finished
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Ended, Plan, Step, results
from relay_controller.sandbox_memory import GIB, limit_for
from relay_domain.acceptance import CheckOutcome


@pytest.fixture
def plan() -> Plan:
    return make_plan()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return make_tree(tmp_path)


@pytest.fixture
def trusted(tmp_path: Path) -> Path:
    return make_trusted(tmp_path)


def containers(sandbox: FakeSandbox) -> LeanContainers:
    return LeanContainers(sandbox)  # type: ignore[arg-type]


def build_step(sandbox: FakeSandbox, plan: Plan, tree: Path, trusted: Path, root: Path) -> Any:
    root.mkdir(exist_ok=True)
    return containers(sandbox).build(plan, tree, trusted, root, root / "build.log")


@pytest.mark.parametrize(
    ("script", "ended", "status"),
    [
        (built(), Ended.PASSED, 0),
        (Script(status=20), Ended.FAILED, 20),
        (Script(status=4, writes={"verdict.txt": GOOD.encode()}), Ended.TIMED_OUT, 4),
        (Script(status=3), Ended.BROKEN, 3),
        (Script(status=3, writes={"verdict.txt": GOOD.encode()}), Ended.BROKEN, 3),
        (Script(status=2), Ended.BROKEN, 2),
        (Script(status=126), Ended.BROKEN, 126),
        (Script(status=127), Ended.BROKEN, 127),
        (Script(status=1), Ended.BROKEN, 1),
        (Script(status=137), Ended.BROKEN, 137),
        (Script(status=143), Ended.BROKEN, 143),
        (Script(status=137, oom=True), Ended.BROKEN, 137),
        (Script(status=137, oom=True, phase=True), Ended.OUT_OF_MEMORY, 137),
        (Script(status=None), Ended.TIMED_OUT, None),
        (Script(status=4), Ended.TIMED_OUT, 4),
        (Script(status=5), Ended.PASSED, 5),
    ],
)
def test_the_build_exit_status_decides_whose_fault_it_was(
    plan: Plan,
    tree: Path,
    trusted: Path,
    tmp_path: Path,
    script: Script,
    ended: Ended,
    status: int | None,
) -> None:
    export, step = build_step(FakeSandbox(script), plan, tree, trusted, tmp_path)
    assert (step.ended, step.status) == (ended, status)
    assert (export is not None) == (script.status == 0)


@pytest.mark.parametrize("status", [1, 2, 126, 127])
def test_a_build_that_ends_abnormally_after_the_candidates_code_began_is_the_candidates(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path, status: int
) -> None:
    export, step = build_step(
        FakeSandbox(Script(status=status, phase=True)), plan, tree, trusted, tmp_path
    )
    assert export is None
    assert (step.ended, step.status) == (Ended.FAILED, status)
    assert step.detail == f"the build stopped with status {status} while it compiled the proof"


@pytest.mark.parametrize("status", [137, 143])
def test_a_build_killed_by_a_signal_after_the_candidates_code_began_is_the_candidates(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path, status: int
) -> None:
    export, step = build_step(
        FakeSandbox(Script(status=status, phase=True)), plan, tree, trusted, tmp_path
    )
    assert export is None
    assert (step.ended, step.status, step.signal) == (Ended.SIGNALLED, status, status - 128)


def test_a_driver_that_died_before_any_candidate_code_ran_is_still_the_images_fault(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    _, step = build_step(FakeSandbox(Script(status=137)), plan, tree, trusted, tmp_path)
    assert step.ended is Ended.BROKEN


def test_the_marker_is_found_whatever_the_candidate_printed_after_it(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    class Flooding(FakeSandbox):
        def run_finished(self, *args: Any, **kwargs: Any) -> Finished:
            kwargs["log"].write_bytes(b"relay-phase candidate\n" + b"x" * (3 << 20))
            return Finished(137)

    _, step = build_step(Flooding(Script()), plan, tree, trusted, tmp_path)
    assert step.ended is Ended.SIGNALLED


def test_a_build_that_timed_out_carries_its_limit_in_the_shared_wording(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    _, step = build_step(FakeSandbox(Script(status=None)), plan, tree, trusted, tmp_path)
    assert step.detail == limit_line(600)


def test_a_build_that_exits_cleanly_without_an_export_is_a_failed_export(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    export, step = build_step(FakeSandbox(Script()), plan, tree, trusted, tmp_path)
    assert export is None
    assert (step.ended, step.status) == (Ended.PASSED, 5)


def test_a_build_that_leaves_a_link_in_place_of_the_export_has_no_export(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    class Linking(FakeSandbox):
        def run_finished(self, *args: Any, **kwargs: Any) -> Finished:
            (kwargs["out"] / "proof.export").symlink_to("/etc/hostname")
            return Finished(0)

    export, step = build_step(Linking(Script()), plan, tree, trusted, tmp_path)
    assert export is None
    assert step.status == 5


def test_a_sandbox_that_fails_during_the_build_is_broken_and_a_refused_output_is_failed(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    broken = FakeSandbox(Script(raises=SandboxError("docker died")))
    _, step = build_step(broken, plan, tree, trusted, tmp_path / "one")
    assert (step.ended, step.detail) == (Ended.BROKEN, "the sandbox failed: docker died")
    refused = FakeSandbox(Script(raises=RefusedError("a link")))
    _, step = build_step(refused, plan, tree, trusted, tmp_path / "two")
    assert step.ended is Ended.FAILED


def test_a_proof_file_that_is_a_link_or_missing_or_huge_is_failed_without_a_container(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    sandbox = FakeSandbox(built())
    (tree / "Proofs/A.lean").unlink()
    assert (
        build_step(sandbox, plan, tree, trusted, tmp_path)[1].detail == "the proof file is missing"
    )
    (tree / "Proofs/A.lean").symlink_to(trusted)
    assert (
        build_step(sandbox, plan, tree, trusted, tmp_path)[1].detail == "the proof file is missing"
    )
    (tree / "Proofs/A.lean").unlink()
    (tree / "Proofs/A.lean").write_bytes(b"x" * ((1 << 20) + 1))
    assert (
        build_step(sandbox, plan, tree, trusted, tmp_path)[1].detail
        == "the proof file is too large"
    )
    assert sandbox.calls == []


def verify_with(script: Script, plan: Plan, trusted: Path, tmp_path: Path) -> Any:
    export = tmp_path / "proof.export"
    export.write_bytes(b"{}\n")
    sandbox = FakeSandbox(built(), script)
    return containers(sandbox).verify(plan, export, trusted, tmp_path, tmp_path / "v.log"), sandbox


@pytest.mark.parametrize(
    ("script", "ended", "status"),
    [
        (Script(writes={"verdict.txt": GOOD.encode()}), Ended.PASSED, 0),
        (Script(status=None), Ended.TIMED_OUT, None),
        (Script(status=4), Ended.TIMED_OUT, 4),
        (Script(status=3), Ended.BROKEN, 3),
        (Script(status=7), Ended.BROKEN, 7),
        (Script(status=2), Ended.BROKEN, 2),
        (Script(status=126), Ended.BROKEN, 126),
        (Script(status=127), Ended.BROKEN, 127),
        (Script(status=1), Ended.BROKEN, 1),
        (Script(status=143), Ended.BROKEN, 143),
        (Script(status=137, oom=True), Ended.OUT_OF_MEMORY, 137),
    ],
)
def test_the_verify_exit_status_decides_whose_fault_it_was(
    plan: Plan, trusted: Path, tmp_path: Path, script: Script, ended: Ended, status: int | None
) -> None:
    (step, verdict), _ = verify_with(script, plan, trusted, tmp_path)
    assert (step.ended, step.status) == (ended, status)
    assert (verdict is not None) == (ended is Ended.PASSED)


LOWERED = limit_for("10g", 8 * GIB)


@pytest.mark.parametrize("candidate_ran", [False, True])
def test_a_build_the_lowered_limit_killed_is_an_environment_error_whoever_ran(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path, candidate_ran: bool
) -> None:
    sandbox = FakeSandbox(Script(status=137, oom=True, limit=LOWERED, phase=candidate_ran))
    export, step = build_step(sandbox, plan, tree, trusted, tmp_path)
    assert export is None
    assert (step.ended, step.detail) == (Ended.BROKEN, LOWERED.killed())
    found = results([lean("lean_challenge", 700)], step, b"", False, Step(Ended.PASSED, 0), None)
    (only,) = found.values()
    assert (only.outcome, only.detail) == (CheckOutcome.ENVIRONMENT_ERROR, LOWERED.killed())


def test_a_verify_the_lowered_limit_killed_is_an_environment_error(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    (step, verdict), _ = verify_with(
        Script(status=137, oom=True, limit=LOWERED), plan, trusted, tmp_path
    )
    assert (step.ended, step.detail, verdict) == (Ended.BROKEN, LOWERED.killed(), None)
    found = results(
        [lean("lean_challenge", 700), lean("lean_recheck", 900)],
        Step(Ended.PASSED, 0),
        b"",
        True,
        step,
        verdict,
    )
    assert {(v.outcome, v.detail) for v in found.values()} == {
        (CheckOutcome.ENVIRONMENT_ERROR, LOWERED.killed())
    }


def test_a_checker_the_machine_killed_is_an_environment_fault_and_never_a_pass(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    (step, verdict), _ = verify_with(Script(status=7), plan, trusted, tmp_path)
    assert step.detail == "the proof checker was killed by the machine"
    found = results(
        [lean("lean_challenge", 700), lean("lean_recheck", 900)],
        Step(Ended.PASSED, 0),
        b"",
        True,
        step,
        verdict,
    )
    assert {item.outcome for item in found.values()} == {CheckOutcome.ENVIRONMENT_ERROR}


def test_a_verify_timeout_carries_its_limit_in_the_shared_wording(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    (step, _), _ = verify_with(Script(status=None), plan, trusted, tmp_path)
    assert step.detail == limit_line(900)


@pytest.mark.parametrize("error", [SandboxError("docker died"), RefusedError("a link")])
def test_a_sandbox_or_output_fault_in_the_verify_step_is_never_the_candidates(
    plan: Plan, trusted: Path, tmp_path: Path, error: Exception
) -> None:
    (step, verdict), _ = verify_with(Script(raises=error), plan, trusted, tmp_path)
    assert (step.ended, verdict) == (Ended.BROKEN, None)


@pytest.mark.parametrize(
    "text",
    [b"", b"nonsense\n", GOOD.encode() + b"extra=1\n", b"\xff\xfe", b"x" * 5000],
)
def test_a_verdict_that_cannot_be_read_gives_no_verdict(
    plan: Plan, trusted: Path, tmp_path: Path, text: bytes
) -> None:
    (step, verdict), _ = verify_with(Script(writes={"verdict.txt": text}), plan, trusted, tmp_path)
    assert (step.ended, verdict) == (Ended.PASSED, None)


def test_the_verify_step_is_given_its_time_and_the_allowed_axioms(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    _, sandbox = verify_with(Script(writes={"verdict.txt": GOOD.encode()}), plan, trusted, tmp_path)
    assert sandbox.calls[0]["argv"][3:] == ["verify", "900", "propext"]
