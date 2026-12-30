"""LeanContainers against a scripted sandbox and no Docker: how each step ends."""

import errno
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from lean_fake import (
    GOOD,
    Contained,
    FakeSandbox,
    Script,
    built,
    make_plan,
    make_tree,
    make_trusted,
)
from lean_support import ALL, lean

from relay_controller.check_result import limit_line
from relay_controller.container import RefusedError, SandboxError
from relay_controller.container_start import Finished
from relay_controller.lean_container import LeanContainers, _stage_candidate
from relay_controller.lean_digest import Observed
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
        def run_finished(self, argv: list[str], *args: Any, **kwargs: Any) -> Finished:
            if argv[3] == "trust":
                return super().run_finished(argv, *args, **kwargs)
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
        def run_finished(self, argv: list[str], *args: Any, **kwargs: Any) -> Finished:
            if argv[3] == "trust":
                return super().run_finished(argv, *args, **kwargs)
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
    assert build_step(sandbox, plan, tree, trusted, tmp_path)[1].detail == (
        f"the proof file is too large: {(1 << 20) + 1} bytes, the limit is {1 << 20} bytes"
    )
    assert sandbox.calls == []


def test_a_proof_that_raises_a_compile_limit_is_refused_before_any_container(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    sandbox = FakeSandbox(built())
    (tree / "Proofs/A.lean").write_text(
        "set_option maxHeartbeats 99999999 in\ntheorem t : True := trivial\n"
    )
    export, step = build_step(sandbox, plan, tree, trusted, tmp_path)
    assert export is None
    assert step.ended is Ended.FAILED
    assert (
        step.detail == "the proof file sets maxHeartbeats to 99999999, above the limit of 10000000"
    )
    assert sandbox.calls == []
    found = results(ALL, step, b"", False, None, None)
    assert found["lean-build"].outcome is CheckOutcome.FAILED
    assert found["lean-build"].detail == step.detail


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


LOWERED = limit_for("10g", 8 * GIB)


def verify_in(
    script: Script, plan: Plan, trusted: Path, tmp_path: Path, **options: Any
) -> tuple[Step, dict[str, str] | None]:
    """Verify in the real sandbox, the container ending as `script` says."""
    export = tmp_path / "proof.export"
    export.write_bytes(b"{}\n")
    sandbox = Contained(built(), script, **options)
    return LeanContainers(sandbox).verify(plan, export, trusted, tmp_path, tmp_path / "v.log")


def test_a_sandbox_fault_in_the_verify_step_is_never_the_candidates(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    script = Script(raises=SandboxError("docker died"))
    (step, verdict), _ = verify_with(script, plan, trusted, tmp_path)
    assert (step.ended, step.detail, verdict) == (
        Ended.BROKEN,
        "the sandbox failed: docker died",
        None,
    )


def test_a_tree_a_finished_verify_driver_left_that_is_refused_fails_the_checks_it_decides(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    step, verdict = verify_in(Script(), plan, trusted, tmp_path, core=True)
    assert (step.ended, step.status, verdict) == (Ended.FAILED, None, None)
    checks = [lean("lean_challenge", 700), lean("lean_recheck", 900)]
    found = results(checks, Step(Ended.PASSED, 0), b"", True, step, verdict)
    assert {(item.outcome, item.detail) for item in found.values()} == {
        (CheckOutcome.FAILED, "the verification left output that is not accepted")
    }


UNFINISHED = {
    "segfault": Script(status=139),
    "abort": Script(status=134),
    "killed": Script(status=137),
    "terminated": Script(status=143),
    "memory limit": Script(status=137, oom=True),
    "lowered memory limit": Script(status=137, oom=True, limit=LOWERED),
    "compiler killed": Script(status=8),
    "checker killed": Script(status=7),
    "no status": Script(status=None),
    "out of time": Script(status=4),
    "trusted side unusable": Script(status=3),
    "usage": Script(status=2),
    "crash": Script(status=1),
}


@pytest.mark.parametrize("script", UNFINISHED.values(), ids=UNFINISHED.keys())
def test_a_refused_tree_of_a_verify_driver_that_did_not_finish_is_a_sandbox_failure(
    plan: Plan, trusted: Path, tmp_path: Path, script: Script
) -> None:
    step, _ = verify_in(script, plan, trusted, tmp_path, core=True)
    assert step.ended is Ended.BROKEN
    assert step.detail == "the sandbox failed: the copy holds more than 65536 bytes"


@pytest.mark.parametrize("error", [errno.EIO, errno.ENOENT, errno.EPERM, errno.ESTALE])
def test_verify_output_this_machine_cannot_read_blames_the_sandbox(
    plan: Plan, trusted: Path, tmp_path: Path, error: int
) -> None:
    step, _ = verify_in(Script(), plan, trusted, tmp_path, unreadable=error)
    assert step.ended is Ended.BROKEN
    assert step.detail.startswith("the sandbox failed: ")
    assert os.strerror(error) in step.detail


@pytest.mark.parametrize("status", [5, 6, 20])
def test_a_status_the_verify_driver_never_returns_is_an_environment_error(
    plan: Plan, trusted: Path, tmp_path: Path, status: int
) -> None:
    (step, verdict), _ = verify_with(Script(status=status), plan, trusted, tmp_path)
    found = results([lean("lean_challenge", 700)], Step(Ended.PASSED, 0), b"", True, step, verdict)
    (only,) = found.values()
    assert only.outcome is CheckOutcome.ENVIRONMENT_ERROR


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
    assert sandbox.calls[-1]["argv"][3:] == ["verify", "900", "propext"]


class _Oleans(FakeSandbox):
    """A trust container that exits cleanly and leaves its compiled modules as `kind` says."""

    kind = "missing"

    def run_finished(self, argv: list[str], *args: Any, **kwargs: Any) -> Finished:
        done = super().run_finished(argv, *args, **kwargs)
        if argv[3] == "trust":
            (kwargs["out"] / "oleans").rmdir()
            if self.kind == "link":
                (kwargs["out"] / "oleans").symlink_to("/etc")
            elif self.kind == "file":
                (kwargs["out"] / "oleans").write_bytes(b"x")
        return done


def _oleans(kind: str) -> FakeSandbox:
    found = _Oleans(built())
    found.kind = kind
    return found


def _trust(script: Script) -> FakeSandbox:
    return FakeSandbox(built(), trust=script)


ENV, INCONCLUSIVE = CheckOutcome.ENVIRONMENT_ERROR, CheckOutcome.INCONCLUSIVE
TRUST_FAILURES: dict[str, tuple[Callable[[], FakeSandbox], CheckOutcome]] = {
    "exit 3": (lambda: _trust(Script(status=3)), ENV),
    "exit 4": (lambda: _trust(Script(status=4)), INCONCLUSIVE),
    "timeout": (lambda: _trust(Script(status=None)), INCONCLUSIVE),
    "oom": (lambda: _trust(Script(status=137, oom=True)), ENV),
    "exit 20": (lambda: _trust(Script(status=20)), ENV),
    "exit 5": (lambda: _trust(Script(status=5)), ENV),
    "exit 6": (lambda: _trust(Script(status=6)), ENV),
    "exit 7": (lambda: _trust(Script(status=7)), ENV),
    "exit 1": (lambda: _trust(Script(status=1)), ENV),
    "refused": (lambda: _trust(Script(raises=RefusedError("a link"))), ENV),
    "sandbox": (lambda: _trust(Script(raises=SandboxError("died"))), ENV),
    "no targets": (lambda: _trust(Script(writes={})), ENV),
    "big targets": (
        lambda: _trust(Script(writes={"targets.json": b"x" * ((1 << 20) + 1)})),
        ENV,
    ),
    "no oleans": (lambda: _oleans("missing"), ENV),
    "linked oleans": (lambda: _oleans("link"), ENV),
    "oleans is a file": (lambda: _oleans("file"), ENV),
}


@pytest.mark.parametrize("name", TRUST_FAILURES)
def test_a_trust_container_that_leaves_no_usable_result_ends_the_check_without_a_verdict(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path, name: str
) -> None:
    make, outcome = TRUST_FAILURES[name]
    sandbox = make()
    logs = {item.id: tmp_path / f"{item.id}.log" for item in ALL}
    found = containers(sandbox).run(plan, ALL, tree, trusted, logs)
    assert [call["step"] for call in sandbox.calls] == ["trust"]
    assert found["lean-build"].outcome is outcome
    others = {found[key].outcome for key in ("lean-challenge", "lean-axioms", "lean-recheck")}
    assert others == {CheckOutcome.NOT_RUN}
    other = make()
    root = tmp_path / "again"
    root.mkdir()
    prepared = _stage_candidate(plan, tree, root, Observed())
    prepared.trusted = trusted
    export, step = containers(other)._build(prepared, root / "b.log")
    assert export is None
    assert step.ended is not Ended.PASSED
    assert prepared.compiled is False
    assert [call["step"] for call in other.calls] == ["trust"]


def test_a_trust_container_that_times_out_says_the_trusted_build_did(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    sandbox = _trust(Script(status=None))
    _, step = build_step(sandbox, plan, tree, trusted, tmp_path)
    assert step.detail == f"the trusted build {limit_line(plan.verify_seconds)}"
    assert step.seconds == plan.verify_seconds


def test_a_result_the_controller_cannot_move_ends_the_check_as_broken(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Path, target: Any) -> Any:
        raise OSError("no")

    monkeypatch.setattr(Path, "replace", refuse)
    sandbox = FakeSandbox(built())
    export, step = build_step(sandbox, plan, tree, trusted, tmp_path)
    assert export is None
    assert (step.ended, step.detail) == (Ended.BROKEN, "the trusted build's result was not kept")
    assert [call["step"] for call in sandbox.calls] == ["trust"]


def test_a_leftover_tree_that_cannot_be_removed_ends_the_check_as_broken(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root removes a read-only tree")
    stuck = tmp_path / "trusted-oleans" / "sub"
    stuck.mkdir(parents=True)
    (stuck / "old.olean").write_text("x")
    stuck.chmod(0o555)
    try:
        sandbox = FakeSandbox(built())
        export, step = build_step(sandbox, plan, tree, trusted, tmp_path)
    finally:
        stuck.chmod(0o755)
    assert export is None
    assert step.ended is Ended.BROKEN
    assert [call["step"] for call in sandbox.calls] == ["trust"]


@pytest.mark.parametrize("status", range(256))
def test_no_exit_status_of_the_trust_container_but_zero_passes_or_blames_the_candidate(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path, status: int
) -> None:
    sandbox = _trust(Script(status=status, writes={"targets.json": b'[["t"]]'}))
    prepared = _stage_candidate(plan, tree, tmp_path, Observed())
    prepared.trusted = trusted
    stopped = containers(sandbox)._trust(prepared, tmp_path / "log")
    if status == 0:
        assert stopped is None
        assert prepared.compiled
    else:
        assert stopped is not None
        assert stopped.ended in (Ended.BROKEN, Ended.TIMED_OUT)
        assert not prepared.compiled
