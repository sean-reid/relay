"""How `prove` reads the Lean checks' results: which failures are the sorry's, which are not, what
is filed as an environment problem, and what happens when no check could run."""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml
from lean_support import PROOF_FILE, TRUSTED
from prove_support import command, prepared
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.main import main
from relay_controller.prove import prove
from relay_controller.prove_classify import Kind
from relay_controller.prove_handoff import load_handoff
from relay_controller.prove_lean import unrunnable
from relay_controller.prove_report import Report, as_json, as_table
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

BUILD, STATEMENT, AXIOMS, KERNEL = "proof-builds", "proof-statement", "proof-axioms", "proof-kernel"
SORRY = {PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
PASSED = Executed(CheckOutcome.PASSED, 0, "")
NOT_BUILT = Executed(CheckOutcome.NOT_RUN, None, "the build did not pass")
SANDBOX = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("no space left"), Fault.SANDBOX
)
SORRY_FAILS = {
    BUILD: PASSED,
    STATEMENT: PASSED,
    AXIOMS: Executed(CheckOutcome.FAILED, 1, "axioms: sorryAx"),
    KERNEL: Executed(CheckOutcome.FAILED, 1, "kernel: rejected"),
}


class Lean:
    """A runner that answers each Lean check with the result the test gives it."""

    isolated = True

    def __init__(self, answers: dict[str, Executed]) -> None:
        self._answers = answers

    def lean(
        self,
        plan: object,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: dict[str, Path],
        reuse: object = None,
    ) -> dict[str, Executed]:
        return {item.id: self._answers[item.id] for item in definitions}

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        log.write_text("AssertionError: reach is missing\n", encoding="utf-8")
        return Executed(CheckOutcome.FAILED, 1, "exit status 1")


def proved(
    repo: Repo,
    tmp_path: Path,
    answers: dict[str, Executed],
    base: str = "lean-proof",
    **extra: object,
) -> tuple[dict[str, Kind], list[str], dict[str, str]]:
    handoff = load_handoff(prepared(repo, base, files=SORRY, **extra))  # type: ignore[arg-type]
    problems: list[str] = []
    report = prove(
        handoff, tmp_path / "scratch", Lean(answers), environment_problem=problems.append
    )
    return (
        {line.check: line.classification for line in report.lines},
        problems,
        {line.check: line.reason for line in report.lines},
    )


def test_a_sorry_fails_the_axioms_and_the_kernel_and_files_no_environment_note(
    repo: Repo, tmp_path: Path
) -> None:
    kinds, problems, _ = proved(repo, tmp_path, SORRY_FAILS)
    assert kinds == {
        BUILD: Kind.PASSES,
        STATEMENT: Kind.PASSES,
        AXIOMS: Kind.FAILS,
        KERNEL: Kind.FAILS,
    }
    assert problems == []


def test_a_build_error_is_a_wrong_reason_and_files_no_environment_note(
    repo: Repo, tmp_path: Path
) -> None:
    answers = {
        BUILD: Executed(CheckOutcome.FAILED, 1, "error: unknown identifier"),
        STATEMENT: NOT_BUILT,
        AXIOMS: NOT_BUILT,
        KERNEL: NOT_BUILT,
    }
    kinds, problems, reasons = proved(repo, tmp_path, answers)
    assert set(kinds.values()) == {Kind.WRONG_REASON}
    assert "unknown identifier" in reasons[BUILD]
    assert problems == []


@pytest.mark.parametrize(
    "kernel",
    [
        Executed(CheckOutcome.INCONCLUSIVE, None, "timed out after 5 seconds", Fault.TIMED_OUT),
        Executed(CheckOutcome.INCONCLUSIVE, 137, "was stopped by signal 9", Fault.SIGNALLED, 9),
        Executed(CheckOutcome.FAILED, 137, "the verifier ran out of memory"),
        Executed(CheckOutcome.FAILED, 1, "axioms: sorryAx"),
        Executed(CheckOutcome.FAILED, 1, ""),
    ],
    ids=["timeout", "signal", "out of memory", "another line", "no detail"],
)
def test_a_recheck_that_fails_for_any_reason_but_the_kernel_is_not_a_failure(
    repo: Repo, tmp_path: Path, kernel: Executed
) -> None:
    kinds, _, _ = proved(repo, tmp_path, SORRY_FAILS | {KERNEL: kernel})
    assert kinds[KERNEL] is Kind.WRONG_REASON
    assert kinds[AXIOMS] is Kind.FAILS


@pytest.mark.parametrize(
    "axioms",
    [
        Executed(CheckOutcome.FAILED, 1, "axioms: Lean.ofReduceBool"),
        Executed(CheckOutcome.FAILED, 137, "the verifier ran out of memory"),
        Executed(CheckOutcome.INCONCLUSIVE, None, "timed out after 5 seconds", Fault.TIMED_OUT),
    ],
    ids=["another axiom", "out of memory", "timeout"],
)
def test_an_axioms_check_fails_for_the_sorry_only_when_it_names_sorry_ax(
    repo: Repo, tmp_path: Path, axioms: Executed
) -> None:
    kinds, _, _ = proved(repo, tmp_path, SORRY_FAILS | {AXIOMS: axioms})
    assert kinds[AXIOMS] is Kind.WRONG_REASON


BUILD_SANDBOX = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("no space left on device")
)
BROKEN_VERIFY = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("the daemon went away")
)
SHAPES = {
    "the build step": {
        BUILD: BUILD_SANDBOX,
        STATEMENT: NOT_BUILT,
        AXIOMS: NOT_BUILT,
        KERNEL: NOT_BUILT,
    },
    "the verify step": {
        BUILD: PASSED,
        STATEMENT: BROKEN_VERIFY,
        AXIOMS: BROKEN_VERIFY,
        KERNEL: BROKEN_VERIFY,
    },
    "the exception path": dict.fromkeys(SORRY_FAILS, SANDBOX),
    "an unreadable verdict": SORRY_FAILS
    | {KERNEL: Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "the verifier left no result")},
}


@pytest.mark.parametrize("answers", SHAPES.values(), ids=SHAPES.keys())
def test_an_environment_error_in_any_check_leaves_the_structure_reading(
    repo: Repo, tmp_path: Path, answers: dict[str, Executed]
) -> None:
    kinds, problems, reasons = proved(repo, tmp_path, answers)
    assert set(kinds.values()) == {Kind.NOT_EXECUTED}
    assert all("because of the environment" in reason for reason in reasons.values())
    assert all("rerun prove" in reason for reason in reasons.values())
    assert all(reason.endswith("structure: ok") for reason in reasons.values())
    assert problems == []


def scoped(directory: Path, report: Report, tmp_path: Path, *flags: str) -> tuple[int, str]:
    proof = tmp_path / "proof.json"
    proof.write_text(as_json(report))
    done = CliRunner().invoke(app, ["scope", str(directory), "--proof", str(proof), *flags])
    return done.exit_code, done.output


@pytest.mark.parametrize("step", ["the build step", "the verify step"])
def test_scope_accepts_the_structure_reading_and_refuses_a_wrong_reason(
    repo: Repo, tmp_path: Path, step: str
) -> None:
    directory = prepared(repo, "lean-proof", files=SORRY)
    handoff = load_handoff(directory)
    report = prove(handoff, tmp_path / "scratch", Lean(SHAPES[step]))
    assert "rerun prove" in as_table(report)
    code, output = scoped(directory, report, tmp_path)
    assert (code, "does not prove the handoff" in output) == (0, False)
    broken = {BUILD: Executed(CheckOutcome.FAILED, 1, "error: nope")} | dict.fromkeys(
        (STATEMENT, AXIOMS, KERNEL), NOT_BUILT
    )
    report = prove(handoff, tmp_path / "again", Lean(broken))
    code, output = scoped(directory, report, tmp_path)
    assert code != 0
    assert "the proof does not prove the handoff" in output


def test_a_changed_statement_is_a_wrong_reason(repo: Repo, tmp_path: Path) -> None:
    changed = Executed(CheckOutcome.FAILED, 1, "statement: changed")
    kinds, _, reasons = proved(repo, tmp_path, SORRY_FAILS | {STATEMENT: changed})
    assert kinds[STATEMENT] is Kind.WRONG_REASON
    assert "statement: changed" in reasons[STATEMENT]


def test_a_failure_line_with_no_verify_step_behind_it_is_not_a_right_reason(
    repo: Repo, tmp_path: Path
) -> None:
    forged = {AXIOMS: SORRY_FAILS[AXIOMS], STATEMENT: NOT_BUILT, KERNEL: NOT_BUILT, BUILD: PASSED}
    kinds, _, _ = proved(repo, tmp_path, forged)
    assert kinds[AXIOMS] is Kind.WRONG_REASON


@pytest.mark.parametrize(
    "detail", ["axioms: sorryAx\nnote", "axioms: sorryAx, Mystery", "kernel: rejected: yes"]
)
def test_only_the_verifiers_own_lines_are_right_reasons(
    repo: Repo, tmp_path: Path, detail: str
) -> None:
    answers = SORRY_FAILS | {
        AXIOMS: Executed(CheckOutcome.FAILED, 1, detail),
        KERNEL: Executed(CheckOutcome.FAILED, 1, detail),
    }
    kinds, _, _ = proved(repo, tmp_path, answers)
    assert kinds[AXIOMS] is kinds[KERNEL] is Kind.WRONG_REASON


def record(outcome: CheckOutcome, detail: str) -> CheckRecord:
    return CheckRecord(
        check_id="c",
        version=1,
        adapter="lean_build",
        outcome=outcome,
        commit="c" * 40,
        exit_status=None,
        detail=detail,
        output=None,
        output_sha256=None,
        input_digest=None,
    )


def test_a_run_is_unrunnable_when_any_record_is_an_environment_error() -> None:
    sandbox = record(CheckOutcome.ENVIRONMENT_ERROR, sandbox_failed_line("no space left"))
    other = record(CheckOutcome.ENVIRONMENT_ERROR, "the trusted file was not available")
    passed = record(CheckOutcome.PASSED, "")
    assert "no space left" in (unrunnable([passed, sandbox]) or "")
    assert unrunnable([other, sandbox]) == "the trusted file was not available"
    assert unrunnable([passed, record(CheckOutcome.FAILED, "x")]) is None
    assert unrunnable([]) is None


def mixed(directory: Path) -> None:
    run = yaml.safe_load((directory / "run.yaml").read_text())
    run["tasks"][0]["acceptance_checks"].append("has-reach")
    (directory / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))


def test_a_handoff_with_command_and_lean_checks_runs_both(repo: Repo, tmp_path: Path) -> None:
    def add(checks: dict[str, list[dict[str, object]]]) -> None:
        checks["checks"].append(command("has-reach", "sh", "-c", "exit 1"))

    kinds, problems, _ = proved(repo, tmp_path, SORRY_FAILS, acceptance=add, touch=mixed)
    assert kinds["has-reach"] is Kind.FAILS
    assert kinds[AXIOMS] is Kind.FAILS
    assert problems == []


def test_without_docker_a_lean_only_handoff_says_the_image_needs_it(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-such-docker.sock")
    assert main(["prove", str(prepared(repo, "lean-proof", files=SORRY)), "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    reasons = [item["reason"] for item in found["tasks"][0]["checks"]]
    assert all("needs the container runner and Docker" in reason for reason in reasons)
