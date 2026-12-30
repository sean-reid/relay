"""How `prove` reads the Lean checks' results: which failures are the sorry's, which are not, what
is filed as an environment problem, and what happens when no check could run."""

import errno
import io
import json
import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from lean_fake import (
    Contained,
    FakeSandbox,
    Script,
    built,
    runner_for,
)
from lean_support import PROOF_FILE, TRUSTED
from prove_support import command, prepared
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller import prove_main
from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.container_start import Finished, start
from relay_controller.crashes import DiskFullError
from relay_controller.main import main
from relay_controller.prove import prove
from relay_controller.prove_classify import Kind
from relay_controller.prove_handoff import load_handoff
from relay_controller.prove_lean import unrunnable, verified_run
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
    handoff = load_handoff(repo.root / ".relay" / "handoffs" / "h")
    report = prove(handoff, tmp_path / "again", Lean(SORRY_FAILS))
    assert {line.check: (line.guard, line.strength) for line in report.lines} == {
        BUILD: (True, "guard"),
        STATEMENT: (True, "guard"),
        AXIOMS: (False, "strong"),
        KERNEL: (False, "strong"),
    }


@pytest.mark.parametrize(
    "axioms",
    [PASSED, Executed(CheckOutcome.FAILED, 1, "axioms: Lean.ofReduceBool")],
    ids=["passed", "another axiom"],
)
def test_a_rejected_kernel_without_sorry_ax_is_a_wrong_reason(
    repo: Repo, tmp_path: Path, axioms: Executed
) -> None:
    kinds, _, _ = proved(repo, tmp_path, SORRY_FAILS | {AXIOMS: axioms})
    assert kinds[KERNEL] is Kind.WRONG_REASON


@pytest.mark.parametrize("call", ["open", "write"])
def test_a_log_write_that_finds_the_disk_full_under_a_lean_container_is_a_wrong_reason(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    class FullSink(io.BytesIO):
        def write(self, data: object) -> int:
            if data:
                raise full
            return 0

    class Filling(FakeSandbox):
        def run_finished(self, argv: list[str], *args: Any, **kwargs: Any) -> Finished:
            if argv[3] != "build":
                return super().run_finished(argv, *args, **kwargs)
            log, opened, popen = kwargs["log"], Path.open, subprocess.Popen

            def full_log(path: Path, mode: str = "r", *rest: Any, **named: Any) -> Any:
                if path != log or mode != "wb":
                    return opened(path, mode, *rest, **named)
                if call == "open":
                    raise full
                return FullSink()

            with monkeypatch.context() as patched:
                patched.setattr(Path, "open", full_log)
                patched.setattr(
                    subprocess, "Popen", lambda _, **named: popen(["echo", "built"], **named)
                )
                return start("relay-lean-full", 30, log, 1 << 20)

    report = prove(
        load_handoff(prepared(repo, "lean-proof", files=SORRY)),
        tmp_path / "scratch",
        runner_for(Filling(Script())),
    )
    assert {line.classification for line in report.lines} == {Kind.WRONG_REASON}
    assert report.lines[0].reason.startswith("the disk filled during the check")
    assert report.lines[0].reason.endswith(os.strerror(errno.ENOSPC))


class Full(Lean):
    """A runner that finds this machine's disk full while it runs the Lean checks."""

    def lean(self, *args: object, **named: object) -> dict[str, Executed]:
        raise DiskFullError("no space left on device")


def test_a_full_disk_the_runner_raises_in_the_lean_run_is_a_wrong_reason(
    repo: Repo, tmp_path: Path
) -> None:
    handoff = load_handoff(prepared(repo, "lean-proof", files=SORRY))
    report = prove(handoff, tmp_path / "scratch", Full({}))
    assert {line.classification for line in report.lines} == {Kind.WRONG_REASON}
    assert report.lines[0].reason.startswith("the disk filled during the check")


def test_a_full_disk_outside_the_lean_run_asks_for_space(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def full(*args: object) -> None:
        raise DiskFullError("no space left on device")

    monkeypatch.setattr(prove_main, "runner_for", full)
    assert main(["prove", str(prepared(repo, "lean-proof", files=SORRY))]) == 3
    assert "free space and rerun prove" in capsys.readouterr().err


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
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("the daemon refused the container")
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
}
UNFIXABLE = {
    "trusted file missing": "the trusted file was not available",
    "trusted file unusable": "the trusted file is not usable",
    "verify crash": "the verification stopped with status 139",
    "no readable verdict": "the verifier left no readable result",
}


@pytest.mark.parametrize("answers", SHAPES.values(), ids=SHAPES.keys())
def test_an_environment_error_in_any_check_leaves_the_structure_reading(
    repo: Repo, tmp_path: Path, answers: dict[str, Executed]
) -> None:
    kinds, problems, reasons = proved(repo, tmp_path, answers)
    assert set(kinds.values()) == {Kind.NOT_EXECUTED}
    assert all("environment failure" in reason for reason in reasons.values())
    assert all("rerun prove" in reason for reason in reasons.values())
    assert all("structure: ok; " in reason for reason in reasons.values())
    assert problems == []


@pytest.mark.parametrize("filler", [90, 900])
def test_the_end_of_the_sandbox_line_is_kept_up_to_the_schema_limit(
    repo: Repo, tmp_path: Path, filler: int
) -> None:
    line = Executed(
        CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("x" * filler + " the end")
    )
    _, _, reasons = proved(repo, tmp_path, dict.fromkeys(SORRY_FAILS, line))
    assert all(len(reason) <= 300 and reason.endswith(" the end") for reason in reasons.values())
    if filler == 90:
        assert all("x" * 90 in reason for reason in reasons.values())


@pytest.mark.parametrize("detail", UNFIXABLE.values(), ids=UNFIXABLE.keys())
def test_a_fault_a_rerun_cannot_fix_is_a_wrong_reason_scope_refuses(
    repo: Repo, tmp_path: Path, detail: str
) -> None:
    broken = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, detail)
    directory = prepared(repo, "lean-proof", files=SORRY)
    report = prove(
        load_handoff(directory), tmp_path / "scratch", Lean(SORRY_FAILS | {KERNEL: broken})
    )
    reasons = {line.check: line.reason for line in report.lines}
    assert report.lines[3].classification is Kind.WRONG_REASON
    assert detail in reasons[KERNEL]
    code, output = scoped(directory, report, tmp_path)
    assert code != 0
    assert "the proof does not prove the handoff" in output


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


@pytest.mark.parametrize(
    "line",
    ["no space left on device", "ENOSPC", "Disk quota exceeded", "File too large"],
)
def test_a_full_disk_under_a_running_container_is_a_wrong_reason(
    repo: Repo, tmp_path: Path, line: str
) -> None:
    directory = prepared(repo, "lean-proof", files=SORRY)
    full = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line(line))
    answers = SHAPES["the build step"] | {BUILD: full}
    report = prove(load_handoff(directory), tmp_path / "scratch", Lean(answers))
    assert {item.classification for item in report.lines} == {Kind.WRONG_REASON}
    first = report.lines[0].reason
    assert first.startswith("the disk filled during the check; free space and rerun prove: ")
    assert first.endswith(line)
    code, output = scoped(directory, report, tmp_path)
    assert code != 0
    assert "the proof does not prove the handoff" in output


@pytest.mark.parametrize(
    "line",
    [
        "docker build failed: no space left on device",
        "could not write the log /x/build.log: [Errno 13] Permission denied",
        "docker image failed: Disk quota exceeded",
    ],
)
def test_a_failure_with_no_container_or_no_disk_text_stays_a_fallback(
    repo: Repo, tmp_path: Path, line: str
) -> None:
    fault = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line(line))
    kinds, _, _ = proved(repo, tmp_path, dict.fromkeys(SORRY_FAILS, fault))
    assert set(kinds.values()) == {Kind.NOT_EXECUTED}


def test_a_tree_a_finished_verify_left_that_is_refused_is_a_wrong_reason_scope_refuses(
    repo: Repo, tmp_path: Path
) -> None:
    directory = prepared(repo, "lean-proof", files=SORRY)
    runner = runner_for(Contained(built(), core=True))
    report = prove(load_handoff(directory), tmp_path / "scratch", runner)
    lines = {line.check: line for line in report.lines}
    assert lines[BUILD].classification is Kind.PASSES
    for check in (STATEMENT, AXIOMS, KERNEL):
        assert lines[check].classification is Kind.WRONG_REASON
        assert "the verification left output that is not accepted" in lines[check].reason
    code, output = scoped(directory, report, tmp_path)
    assert code != 0
    assert "the proof does not prove the handoff" in output


@pytest.mark.parametrize(
    "sandbox",
    [
        lambda: Contained(built(), Script(status=139), core=True),
        lambda: Contained(built(), Script(status=137, oom=True), core=True),
        lambda: Contained(built(), unreadable=errno.EIO),
    ],
    ids=["segfault", "memory limit", "unreadable"],
)
def test_a_refused_verify_tree_that_is_the_machines_leaves_the_structure_reading(
    repo: Repo, tmp_path: Path, sandbox: Callable[[], Contained]
) -> None:
    handoff = load_handoff(prepared(repo, "lean-proof", files=SORRY))
    report = prove(handoff, tmp_path / "scratch", runner_for(sandbox()))
    assert {line.classification for line in report.lines} == {Kind.NOT_EXECUTED}
    assert all("environment failure" in line.reason for line in report.lines)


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


def test_a_run_is_unrunnable_only_when_the_sandbox_failed_a_record() -> None:
    sandbox = record(CheckOutcome.ENVIRONMENT_ERROR, sandbox_failed_line("no space left"))
    other = record(CheckOutcome.ENVIRONMENT_ERROR, "the trusted file was not available")
    passed = record(CheckOutcome.PASSED, "")
    assert "no space left" in (unrunnable([passed, sandbox]) or "")
    assert "no space left" in (unrunnable([other, sandbox]) or "")
    assert unrunnable([passed, other]) is None
    assert unrunnable([passed, record(CheckOutcome.FAILED, "x")]) is None
    assert unrunnable([]) is None


def test_a_lone_failure_line_is_not_a_verified_run(repo: Repo) -> None:
    directory = prepared(repo, "lean-proof", files=SORRY)
    definitions = load_handoff(directory).acceptance.checks
    axioms = [item for item in definitions if item.id == AXIOMS]
    forged = [record(CheckOutcome.FAILED, "axioms: sorryAx")]
    assert verified_run(axioms, forged) is False
    assert verified_run(definitions, forged) is True
    assert verified_run(definitions, [*forged, record(CheckOutcome.NOT_RUN, "x")]) is False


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
