"""The checks of a proof against a scripted sandbox: what each ending means for the verdict."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from lean_fake import (
    GOOD,
    FakeSandbox,
    Script,
    built,
    check,
    make_tree,
    proof_checks,
    runner_for,
)

from relay_controller.container import SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.lean_checks import run_all_checks
from relay_controller.verify import Verdict
from relay_domain.acceptance import CheckOutcome

PASSED_ALL = [CheckOutcome.PASSED] * 4


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return make_tree(tmp_path)


def test_a_build_timeout_is_a_semantic_rejection_and_not_an_infrastructure_retry(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=None)))
    assert [r.outcome for r in records] == [CheckOutcome.FAILED] + [CheckOutcome.NOT_RUN] * 3
    verdict = Verdict(checks=tuple(records))
    assert verdict.refuted
    assert not verdict.transient
    assert not verdict.passed
    assert "a-build timed out after 600 seconds" in verdict.summary


def test_a_verify_timeout_is_a_semantic_rejection_and_not_an_infrastructure_retry(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(built(), Script(status=None)))
    assert [r.outcome for r in records] == [CheckOutcome.PASSED] + [CheckOutcome.FAILED] * 3
    verdict = Verdict(checks=tuple(records))
    assert verdict.refuted
    assert not verdict.transient
    assert "a-challenge timed out after 900 seconds" in verdict.summary


@pytest.mark.parametrize("status", [1, 2, 126, 127, 137, 143])
def test_an_image_fault_burns_no_attempt(tmp_path: Path, tree: Path, status: int) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=status)))
    assert records[0].outcome is CheckOutcome.ENVIRONMENT_ERROR
    verdict = Verdict(checks=tuple(records))
    assert not verdict.refuted
    assert not verdict.transient


def test_a_build_that_compiled_but_could_not_export_records_its_real_status(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=5)))
    assert (records[0].outcome, records[0].exit_status) == (CheckOutcome.PASSED, 5)
    assert records[1].outcome is CheckOutcome.FAILED


def test_the_workers_feedback_leaves_out_the_drivers_timing_lines_but_the_log_keeps_them(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=20)))
    assert "relay-time" not in records[0].detail
    assert "some build output" in records[0].detail
    assert "relay-time build" in (tmp_path / "run" / records[0].output).read_text()


@pytest.mark.parametrize("error", [ValueError("bad"), OSError("disk")])
def test_the_runner_turns_an_exception_from_the_containers_into_an_environment_error_for_every_check(
    tmp_path: Path, tree: Path, error: Exception
) -> None:
    class Raising:
        def run_finished(self, *args: Any, **kwargs: Any) -> Finished:
            raise error

    records = check(tmp_path, tree, Raising())  # type: ignore[arg-type]
    assert [r.outcome for r in records] == [CheckOutcome.ENVIRONMENT_ERROR] * 4
    assert all(r.detail.startswith("the sandbox failed") for r in records)


def test_two_proofs_are_each_built_and_verified_and_the_second_is_not_given_the_firsts_outcome(
    tmp_path: Path, tree: Path
) -> None:
    (tree / "Proofs/B.lean").write_text("theorem u : True := trivial\n")
    first, files_a = proof_checks(tmp_path, "a", "Proofs/A.lean")
    second, files_b = proof_checks(
        tmp_path, "b", "Proofs/B.lean", "theorem u : True := by\n  sorry\n"
    )
    seen: list[str] = []

    class Judging(FakeSandbox):
        last_ok = False

        def run_finished(self, argv: list[str], tree: Path, **kwargs: Any) -> Finished:
            if argv[3] == "trust":
                return super().run_finished(argv, tree, **kwargs)
            if argv[3] == "build":
                seen.append(kwargs["files"]["Proof.lean"].read_text())
                self.last_ok = "theorem t" in seen[-1]
            verdict = GOOD if self.last_ok else GOOD.replace("statement=ok", "statement=changed")
            payload = (
                {"proof.export": b"{}\n"}
                if argv[3] == "build"
                else {"verdict.txt": verdict.encode()}
            )
            for name, data in payload.items():
                (kwargs["out"] / name).write_bytes(data)
            kwargs["log"].write_bytes(b"")
            return Finished(0)

    sandbox = Judging(Script())
    runner = runner_for(sandbox)
    records = run_all_checks(
        [*first, *second], tree, "c" * 40, tmp_path / "run", "evidence", runner, files_a | files_b
    )
    by_id = {r.check_id: r.outcome for r in records}
    assert seen == ["theorem t : True := trivial\n", "theorem u : True := trivial\n"]
    assert [by_id[f"a-{k}"] for k in ("build", "challenge", "axioms", "recheck")] == PASSED_ALL
    assert by_id["b-build"] is CheckOutcome.PASSED
    assert by_id["b-challenge"] is CheckOutcome.FAILED
    assert by_id["b-axioms"] is CheckOutcome.PASSED


def test_an_image_that_cannot_be_built_is_an_environment_error_for_every_check(
    tmp_path: Path, tree: Path
) -> None:
    def refuse(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        raise SandboxError("docker build failed")

    checks, files = proof_checks(tmp_path, "a", "Proofs/A.lean")
    records = run_all_checks(
        checks,
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(Sandboxes(build=refuse)),
        files,
    )
    assert [r.outcome for r in records] == [CheckOutcome.ENVIRONMENT_ERROR] * 4
    assert records[0].detail == "the sandbox failed: docker build failed"
