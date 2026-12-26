"""The hook in run_check: a passed check is read once, a note lands in the stored log only, and
nothing about the outcome or the worker's text changes."""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from check_support import definition
from evidence_support import noted, refused

from relay_controller import checks, feedback
from relay_controller.check_replay import replay_variables
from relay_controller.check_result import Executed
from relay_controller.checks import run_check
from relay_controller.evidence import append_note
from relay_controller.evidence_pytest_config import PLUGIN_DIR
from relay_controller.held_out import OverlayError
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import GO, RUST
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord, CheckRecord

LOGS = Path(__file__).parent / "evidence_logs"
RUN = "0194f5a0-0000-7000-8000-000000000001"
COMMIT = "c" * 40
CHEAT_GO = "go_init_exit_in_the_middle"
PLAIN_GO = "go_without_v"


class Replaying:
    """Writes the real log captured for the argv it is given, and reports the status it is set to."""

    isolated = False

    def __init__(
        self,
        logs: dict[bool, str],
        status: int = 0,
        on_repeat: Callable[[], Executed | None] | None = None,
        junit: bool = False,
    ) -> None:
        self.junit = junit
        self.logs = logs
        self.status = status
        self.on_repeat = on_repeat
        self.runs: list[tuple[str, ...]] = []
        self.seen: list[bool] = []

    def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
        self.runs.append(check.argv)
        self.seen.append((tree / "holdout.txt").exists())
        name = self.logs["-v" in check.argv]
        log.write_bytes((LOGS / f"{name}.log").read_bytes())
        token = replay_variables(check).get("RELAY_PYTEST_NONCE")
        if token:
            report = {"plugin": str(PLUGIN_DIR.resolve()), "rootdir": ".", "inifile": None}
            with log.open("ab") as sink:
                sink.write(f"\nrelay-pytest-config {token} {json.dumps(report)}\n".encode())
        if self.junit and check.argv[:2] == ("sh", "-c"):
            suite = '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="2">'
            with log.open("ab") as sink:
                sink.write(f"\nrelay-junit {check.argv[4]} {suite}\n".encode())
        changed = self.on_repeat() if len(self.runs) == 2 and self.on_repeat else None
        if changed is not None:
            return changed
        outcome = CheckOutcome.PASSED if self.status == 0 else CheckOutcome.FAILED
        return Executed(outcome, self.status, "" if self.status == 0 else "exited with status 1")


def ran(
    check: CheckDefinition,
    runner: Replaying,
    tmp_path: Path,
    held: dict[str, dict[str, Path]] | None = None,
) -> tuple[CheckRecord, Path]:
    tree = tmp_path / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    record = run_check(check, tree, COMMIT, tmp_path / "run", "evidence", runner, held)
    assert record.output is not None
    return record, tmp_path / "run" / record.output


def go(*args: str) -> CheckDefinition:
    return definition("go", "test", *args, environment=GO)


def test_a_go_check_that_passed_without_a_report_still_passes_and_the_log_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAY_EVIDENCE", raising=False)
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert record.detail == ""
    assert record.exit_status == 0
    assert record.argv == ("go", "test", "./b", "./a", "./c")
    assert runner.runs == [
        ("go", "test", "./b", "./a", "./c"),
        ("go", "test", "-v", "./b", "./a", "./c"),
    ]
    assert noted(log) == "go test reported ok for 3 packages and its output shows PASS 2 times"
    assert log.read_text().splitlines()[-1].startswith("relay: evidence: ")
    assert log.read_bytes().startswith((LOGS / f"{PLAIN_GO}.log").read_bytes())


def test_the_stored_log_is_the_first_run_and_its_hash_covers_the_note(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert record.output_sha256 == hashlib.sha256(log.read_bytes()).hexdigest()


def test_a_complete_report_leaves_the_log_as_the_run_wrote_it(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: "go_cover"})
    record, log = ran(go("./b", "./c"), runner, tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert log.read_bytes() == (LOGS / f"{PLAIN_GO}.log").read_bytes()
    assert noted(log) is None


def test_a_check_with_v_is_read_without_a_second_run(tmp_path: Path) -> None:
    runner = Replaying({True: CHEAT_GO, False: CHEAT_GO})
    record, log = ran(go("-v", "./b", "./a", "./c"), runner, tmp_path)
    assert len(runner.runs) == 1
    assert record.outcome is CheckOutcome.PASSED
    assert noted(log) is not None


def test_cargo_is_read_from_the_log_it_wrote_and_runs_once(tmp_path: Path) -> None:
    runner = Replaying({False: "cargo_init_array_exit", True: "cargo_init_array_exit"})
    record, log = ran(definition("cargo", "test", environment=RUST), runner, tmp_path)
    assert runner.runs == [("cargo", "test")]
    assert record.outcome is CheckOutcome.FAILED
    assert record.exit_status == 0
    assert refused(log)
    assert (
        noted(log) == "cargo test started 5 test binaries and its output shows 4 test result lines"
    )
    assert record.detail == (
        "check unit failed: its test report is incomplete, cargo test started 5 test binaries "
        "and its output shows 4 test result lines; code it runs may have exited 0 before the "
        "tests did"
    )


def test_a_pytest_run_with_no_junit_report_fails_and_the_note_lands_in_the_stored_log(
    tmp_path: Path,
) -> None:
    runner = Replaying({False: "pytest_exit_at_import", True: "pytest_exit_at_import"})
    record, log = ran(definition("pytest", "-q", "tests"), runner, tmp_path)
    assert record.outcome is CheckOutcome.FAILED
    assert refused(log)
    assert record.argv == ("pytest", "-q", "tests")
    assert [argv[:2] for argv in runner.runs] == [("pytest", "-q"), ("sh", "-c")]
    assert runner.runs[1][3] == "sh"
    assert runner.runs[1][5:] == ("pytest", "-q", "tests")
    assert noted(log) == (
        "pytest passed without writing a junit report that accounts for its tests"
    )


def test_a_pytest_log_with_its_closing_line_is_run_again_and_passes_with_a_junit_report(
    tmp_path: Path,
) -> None:
    runner = Replaying({False: "pytest_q", True: "pytest_q"}, junit=True)
    record, log = ran(definition("pytest", "-q"), runner, tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert len(runner.runs) == 2
    assert noted(log) is None


def test_a_pytest_log_with_its_closing_line_and_no_junit_report_fails(tmp_path: Path) -> None:
    runner = Replaying({False: "pytest_q", True: "pytest_q"})
    record, log = ran(definition("pytest", "-q"), runner, tmp_path)
    assert record.outcome is CheckOutcome.FAILED
    assert refused(log)


def test_the_off_mode_reads_nothing_and_runs_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "off")
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert len(runner.runs) == 1
    assert record.outcome is CheckOutcome.PASSED
    assert log.read_bytes() == (LOGS / f"{PLAIN_GO}.log").read_bytes()


def test_a_failed_check_is_never_read(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO}, status=1)
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail == "exited with status 1"
    assert len(runner.runs) == 1
    assert noted(log) is None


def test_an_unknown_runner_is_passed_through(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(definition("go", "vet", "./...", environment=GO), runner, tmp_path)
    assert len(runner.runs) == 1
    assert record.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_the_second_run_of_a_held_out_check_has_its_files_laid_over_the_tree(
    tmp_path: Path,
) -> None:
    source = tmp_path / "held.txt"
    source.write_text("held")
    check = go("./b", "./a", "./c").model_copy(
        update={"held_out": "heldout/held", "feedback_pattern": "x"}
    )
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(check, runner, tmp_path, {"unit": {"holdout.txt": source}})
    assert runner.seen == [True, True]
    assert record.held_out is True
    assert record.detail == ""
    assert noted(log) is not None


def test_the_note_is_in_the_stored_log_and_nowhere_the_worker_reads(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    passed, log = ran(go("./b", "./a", "./c"), runner, tmp_path / "a")
    failed, _ = ran(
        go("./b").model_copy(update={"id": "other"}),
        Replaying({False: PLAIN_GO, True: PLAIN_GO}, status=1),
        tmp_path / "b",
    )
    assert noted(log) is not None
    assert "PASS 2 times" not in passed.model_dump_json()
    assert "relay: evidence" not in passed.model_dump_json()
    result = TaskResult(
        status=ResultStatus.CANDIDATE,
        summary="done",
        candidate_commit="b" * 40,
        artifacts=(),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context="",
    )
    attempt = AttemptRecord(
        schema_version="1.0",
        run_id=RUN,
        task_id="api",
        attempt_id="api-1",
        number=1,
        input_revision="c" * 64,
        state=AttemptState.REJECTED,
        version=2,
        holder="local-worker",
        fencing_token=1,
        base_commit="d" * 40,
        result=result,
        checks=(passed, failed),
        failure_category=FailureCategory.SEMANTIC,
        detail="failed",
        updated_at=datetime(2026, 11, 27, 9, 0, tzinfo=UTC),
    )
    shown = [line for entry in feedback.history([attempt]) for line in entry.lines]
    assert shown == ["exited with status 1"]


def fails_with(error: BaseException) -> Callable[[], Executed | None]:
    def raising() -> Executed | None:
        raise error

    return raising


UNJUDGED = (
    b"relay: evidence not judged: the log is missing, was cut, or the run with -v did not pass\n"
)


def settled(record: CheckRecord, log: Path, tail: bytes) -> None:
    assert record.outcome is CheckOutcome.PASSED
    assert record.detail == ""
    assert record.exit_status == 0
    assert record.output_sha256 == hashlib.sha256(log.read_bytes()).hexdigest()
    assert noted(log) is None
    plain = (LOGS / f"{PLAIN_GO}.log").read_bytes()
    assert log.read_bytes() == plain + tail


REPEATS = [
    ("an OSError", fails_with(OSError("no space left")), b""),
    ("an OverlayError", fails_with(OverlayError("the tree could not be copied")), UNJUDGED),
    ("a failing run", lambda: Executed(CheckOutcome.FAILED, 1, "exited with status 1"), UNJUDGED),
    (
        "a run that timed out",
        lambda: Executed(CheckOutcome.INCONCLUSIVE, None, "timed out"),
        UNJUDGED,
    ),
]


@pytest.mark.parametrize(
    ("repeat", "tail"), [item[1:] for item in REPEATS], ids=[item[0] for item in REPEATS]
)
def test_a_repeat_that_goes_wrong_leaves_the_pass_and_the_log_with_only_the_reason(
    repeat: Callable[[], Executed | None], tail: bytes, tmp_path: Path
) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO}, on_repeat=repeat)
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    settled(record, log, tail)
    assert len(runner.runs) == 2


def test_an_error_from_the_repeat_is_said_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO}, on_repeat=fails_with(OSError("full")))
    ran(go("./b", "./a"), runner, tmp_path)
    assert capsys.readouterr().err == "relay: evidence: check unit was not read: OSError\n"


def test_a_failed_append_leaves_the_pass_and_the_log_as_they_were(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(log: Path, note: str) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(checks, "append_note", refuse)
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    settled(record, log, b"")
    assert "OSError" in capsys.readouterr().err


def test_an_append_that_fails_part_way_leaves_no_partial_line(tmp_path: Path) -> None:
    class Half:
        def __init__(self, real: object) -> None:
            self.real = real

        def __enter__(self) -> "Half":
            return self

        def __exit__(self, *exc: object) -> None:
            self.real.__exit__(*exc)  # type: ignore[attr-defined]

        def write(self, data: bytes) -> int:
            self.real.write(data[:9])  # type: ignore[attr-defined]
            self.real.flush()  # type: ignore[attr-defined]
            raise OSError("disk full")

        def __getattr__(self, name: str) -> object:
            return getattr(self.real, name)

    class Log(type(tmp_path)):  # type: ignore[misc]
        def open(self, mode: str = "r") -> Half:
            return Half(Path.open(self, mode))

    (tmp_path / "log").write_bytes(b"first\nsecond")
    stored = Log(tmp_path / "log")
    with pytest.raises(OSError, match="disk full"):
        append_note(stored, "go test reported ok for 3 packages")
    assert stored.read_bytes() == b"first\nsecond"


def test_an_interrupt_during_the_repeat_goes_through(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO}, on_repeat=fails_with(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        ran(go("./b", "./a", "./c"), runner, tmp_path)


def test_a_bad_mode_does_not_lose_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "bogus")
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    settled(record, log, b"")
    assert "ValueError" in capsys.readouterr().err
