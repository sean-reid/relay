"""Runs approved acceptance checks against a clean checkout and records what happened."""

import contextlib
import errno
import hashlib
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, Protocol

from relay_controller.check_replay import replay_variables, with_plugin
from relay_controller.check_result import (
    Executed,
    Fault,
    blamed,
    held_out_sandbox_line,
    limit_line,
    sandbox_failed_line,
)
from relay_controller.copy_room import Took, keep
from relay_controller.crashes import DiskFullError, host_disk_full
from relay_controller.evidence import (
    UNJUDGED_PREFIX,
    Finding,
    Mode,
    append_note,
    config_finding,
    incomplete,
    mode,
)
from relay_controller.evidence_pytest_config import Reading, reading
from relay_controller.held_out import (
    HeldOutFiles,
    OverlayError,
    ShortOfRoomError,
    copied,
    held_lines,
    laid_over,
    limited_feedback,
    read_scanned,
    unavailable,
)
from relay_controller.held_out_names import declared_names
from relay_controller.host_room import below_release, room_paths
from relay_controller.ran_tests import read_log
from relay_domain.acceptance import RUNS_ARGV, CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def is_regular(tree: Path, relative: str) -> bool:
    """A regular file inside the tree, reached without passing through a symlink."""
    path = tree
    for part in Path(relative).parts:
        path = path / part
        try:
            mode = path.lstat().st_mode
        except OSError:
            return False
        if stat.S_ISLNK(mode):
            return False
    return stat.S_ISREG(mode)


def _target_problem(definition: CheckDefinition, tree: Path) -> str | None:
    if definition.target is None:
        return None
    target = tree / definition.target
    if not is_regular(tree, definition.target) or _sha256(target) != definition.target_sha256:
        return f"target {definition.target} is missing or changed"
    return None


def _exited(process: subprocess.Popen[bytes], timeout: float) -> bool:
    """Wait for the leader to exit without reaping it, so its group id stays reserved."""
    if sys.platform == "linux":
        deadline = time.monotonic() + timeout
        while True:
            flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
            try:
                if os.waitid(os.P_PID, process.pid, flags) is not None:
                    return True
            except ChildProcessError:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
    queue = select.kqueue()
    try:
        change = select.kevent(
            process.pid,
            select.KQ_FILTER_PROC,
            select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            select.KQ_NOTE_EXIT,
        )
        return bool(queue.control([change], 1, timeout))
    except ProcessLookupError:
        return True
    finally:
        queue.close()


def _kill_group(process: subprocess.Popen[bytes]) -> int:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    return process.wait()


def _start_failure(program: str, path: str, error: OSError) -> str:
    if (
        isinstance(error, FileNotFoundError)
        and os.sep not in program
        and shutil.which(program, path=path) is None
    ):
        return (
            f"could not start {program}: it is not on the controller's PATH. "
            "The local runner resolves check programs on the PATH the controller was started with."
        )
    return f"could not start {program}: {error}"


MAX_ERROR_CHARS = 500
PROGRAM_ERRORS = (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.ENOEXEC)


def _program_missing(error: OSError, program: str) -> bool:
    """Whether a failed start was the program itself, and not the machine or the directory."""
    return error.errno in PROGRAM_ERRORS and str(error.filename) == program


def _run_to(
    definition: CheckDefinition, tree: Path, sink: BinaryIO, home: str, scratch: str
) -> Executed:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": home,
        "TMPDIR": scratch,
        "LANG": "C.UTF-8",
        "GIT_CEILING_DIRECTORIES": str(tree.parent),
        **replay_variables(definition),
    }
    try:
        process = subprocess.Popen(
            definition.argv,
            cwd=tree,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as error:
        program = definition.argv[0]
        return Executed(
            CheckOutcome.ENVIRONMENT_ERROR,
            None,
            _start_failure(program, env["PATH"], error),
            Fault.UNSTARTABLE if _program_missing(error, program) else None,
        )
    try:
        exited = _exited(process, definition.timeout_seconds)
    except BaseException:
        _kill_group(process)
        raise
    if not exited:
        _kill_group(process)
        return Executed(
            CheckOutcome.INCONCLUSIVE,
            None,
            limit_line(definition.timeout_seconds),
            Fault.TIMED_OUT,
        )
    status = _kill_group(process)
    if status < 0:
        return Executed(
            CheckOutcome.INCONCLUSIVE,
            status,
            f"killed by signal {-status}",
            Fault.SIGNALLED,
            -status,
        )
    if status != 0:
        return Executed(CheckOutcome.FAILED, status, f"exited with status {status}")
    missing = [path for path in definition.required_outputs if not is_regular(tree, path)]
    if missing:
        return Executed(CheckOutcome.FAILED, 0, f"missing required outputs: {', '.join(missing)}")
    return Executed(CheckOutcome.PASSED, 0, "")


def _execute(definition: CheckDefinition, tree: Path, log: Path) -> Executed:
    with (
        tempfile.TemporaryDirectory() as home,
        tempfile.TemporaryDirectory() as scratch,
        log.open("wb") as sink,
    ):
        result = _run_to(definition, tree, sink, home, scratch)
        sink.flush()
        os.fsync(sink.fileno())
    return result


class CheckRunner(Protocol):
    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> Executed | tuple[CheckOutcome, int | None, str]:
        """Run the check in `tree`, write its output to `log`, and say what happened."""
        ...


class LocalRunner:
    """A process on this machine with the controller's own user and network."""

    isolated = False

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        return _execute(definition, tree, log)


LOCAL = LocalRunner()


def run_check(
    definition: CheckDefinition,
    tree: Path,
    commit: str,
    run_directory: Path,
    evidence: str,
    runner: CheckRunner = LOCAL,
    held_out: HeldOutFiles | None = None,
    candidate_program: bool = False,
    candidate_signals: bool = True,
    candidate_setup: bool = False,
    touched: tuple[str, ...] | None = None,
    base_tree: Path | None = None,
) -> CheckRecord:
    """Run one check and record it. A snapshot check also runs on `base_tree`, the tree its
    candidate's outputs are compared with.

    A check that runs out of time is the candidate's failure. So is one killed by a signal,
    unless `candidate_signals` is false, one whose program could not start, when
    `candidate_program` says the candidate controls that program, and one whose environment's
    setup failed, when `candidate_setup` says the candidate changed what the setup reads.
    """

    def record(
        outcome: CheckOutcome,
        detail: str,
        exit_status: int | None = None,
        output: str | None = None,
        output_sha256: str | None = None,
    ) -> CheckRecord:
        return CheckRecord(
            check_id=definition.id,
            version=definition.version,
            adapter=definition.adapter,
            outcome=outcome,
            commit=commit,
            argv=definition.argv,
            exit_status=exit_status,
            detail=detail,
            output=output,
            output_sha256=output_sha256,
            held_out=definition.held_out is not None,
        )

    if definition.adapter not in RUNS_ARGV:
        detail = f"no local verifier for the {definition.adapter.value} adapter"
        return record(CheckOutcome.ENVIRONMENT_ERROR, detail)
    if definition.adapter is CheckAdapter.SNAPSHOT:
        if base_tree is None:
            return record(CheckOutcome.ENVIRONMENT_ERROR, "a snapshot check was given no base tree")
        from relay_controller.snapshot_checks import SnapshotRunner

        runner = SnapshotRunner(runner, base_tree, (held_out or {}).get(definition.id))
    problem = _target_problem(definition, tree)
    if problem:
        if definition.held_out is None:
            return record(CheckOutcome.FAILED, problem)
        return record(CheckOutcome.FAILED, limited_feedback(definition.id, None, b""))
    relative = f"{evidence}/{definition.id}.log"
    log = run_directory / relative
    log.parent.mkdir(parents=True, exist_ok=True)
    read = _reading(definition)
    try:
        executed = Executed(*_execute_in(definition, tree, log, runner, held_out, read))
    except ShortOfRoomError as error:
        if below_release(*room_paths(run_directory)):
            raise DiskFullError(str(error)) from error
        with log.open("a", encoding="utf-8") as sink:
            sink.write(f"relay: {str(error)[:MAX_ERROR_CHARS]}\n")
        detail = (
            held_out_sandbox_line(definition.id)
            if definition.held_out
            else sandbox_failed_line(error)
        )
        return record(CheckOutcome.ENVIRONMENT_ERROR, detail, None, relative, _sha256(log))
    except OverlayError as error:
        if host_disk_full(error, run_directory):
            raise DiskFullError(str(error)) from error
        what = (
            "the held-out files could not be laid over the tree"
            if definition.held_out
            else "the tree could not be copied or removed"
        )
        with log.open("a", encoding="utf-8") as sink:
            sink.write(f"relay: {what}: {str(error)[:MAX_ERROR_CHARS]}\n")
        detail = (
            unavailable(definition.id, CheckOutcome.ENVIRONMENT_ERROR, None)
            if definition.held_out
            else f"check {definition.id} could not be run"
        )
        return record(CheckOutcome.ENVIRONMENT_ERROR, detail, None, relative, _sha256(log))
    outcome, status, detail, fault = executed[:4]
    if outcome is CheckOutcome.PASSED and definition.adapter is CheckAdapter.COMMAND:
        refused = _note_evidence(definition, tree, log, runner, held_out, touched, read)
        if refused is not None:
            return record(CheckOutcome.FAILED, refused, status, relative, _sha256(log))
    blame = blamed(
        definition.id,
        definition.timeout_seconds,
        executed,
        candidate_program,
        candidate_signals,
        candidate_setup,
    )
    if definition.held_out is not None and outcome is not CheckOutcome.PASSED:
        if outcome is CheckOutcome.FAILED and fault is None:
            files = (held_out or {}).get(definition.id, {})
            shown = limited_feedback(
                definition.id,
                definition.feedback_pattern,
                read_scanned(log),
                declared_names(definition, files),
                held_lines(files),
            )
        else:
            shown = unavailable(definition.id, outcome, fault)
        with log.open("a", encoding="utf-8") as sink:
            sink.write(f"relay: {detail}\n")
        detail = shown
        if blame is not None:
            outcome = CheckOutcome.FAILED
    elif blame is not None:
        outcome, detail = CheckOutcome.FAILED, blame
    return record(outcome, detail, status, relative, _sha256(log))


def _execute_in(
    definition: CheckDefinition,
    tree: Path,
    log: Path,
    runner: CheckRunner,
    held_out: HeldOutFiles | None,
    read: Reading | None = None,
) -> Executed | tuple[CheckOutcome, int | None, str]:
    took: list[Took] = []
    report = took.append if getattr(runner, "isolated", False) else None
    if definition.held_out is None:
        with copied(tree, report) as copy, _plugin(read, copy):
            executed = runner.execute(definition, copy, log)
    else:
        files = (held_out or {}).get(definition.id)
        if not files:
            raise OverlayError("no held-out files were given")
        if definition.adapter is CheckAdapter.SNAPSHOT:
            from relay_controller.snapshot_checks import command_files

            files = command_files(definition, files)
        with (
            laid_over(tree, files, report) if files else copied(tree, report) as copy,
            _plugin(read, copy),
        ):
            executed = runner.execute(definition, copy, log)
    for item in took:
        with contextlib.suppress(OSError):
            keep(log, item.line())
    return executed


def _reading(definition: CheckDefinition) -> Reading | None:
    """The plugin run a pytest command check gets, whatever the evidence mode."""
    if definition.adapter is not CheckAdapter.COMMAND:
        return None
    return reading(definition.argv)


def _plugin(read: Reading | None, copy: Path) -> contextlib.AbstractContextManager[None]:
    return with_plugin(read, copy) if read else contextlib.nullcontext()


def _note_evidence(
    definition: CheckDefinition,
    tree: Path,
    log: Path,
    runner: CheckRunner,
    held_out: HeldOutFiles | None,
    touched: tuple[str, ...] | None = None,
    read: Reading | None = None,
) -> str | None:
    """Note an incomplete test report in the stored log. Where no honest run ends without a
    report the check fails, and the line to record as its detail is returned; elsewhere the note
    is a warning. A pass is never lost to an error here: it drops the note and says so on stderr."""
    if read is not None:
        try:
            unsound = config_finding(log, read, touched)
        except Exception as error:
            said = f"the configuration pytest read could not be judged: {type(error).__name__}"
            unsound = Finding(said, True, enforced=True)
        if unsound is not None:
            append_note(log, f"failed: {unsound}")
            return _refusal(definition, unsound)
    try:
        wanted = mode()
        if wanted is Mode.OFF:
            return None
        why: list[str] = []
        note = incomplete(
            definition,
            tree,
            log,
            lambda repeat: _passing_log(repeat, tree, runner, held_out),
            (held_out or {}).get(definition.id),
            why,
            touched,
        )
        if note is None:
            if why:
                append_note(log, "; ".join(why), UNJUDGED_PREFIX)
            return None
        if note.fatal and (wanted is Mode.ENFORCE or note.enforced):
            append_note(log, f"failed: {note}")
            return _refusal(definition, note)
        append_note(log, note)
        found = getattr(runner, "found_incomplete", None)
        if callable(found):
            found(definition.id, note)
    except Exception as error:
        print(
            f"relay: evidence: check {definition.id} was not read: {type(error).__name__}",
            file=sys.stderr,
        )
    return None


def _refusal(definition: CheckDefinition, note: str) -> str:
    """What the next attempt is told when a check passed without a complete test report. A
    held-out check names nothing of its tests."""
    why = getattr(note, "held_out", None)
    if getattr(note, "enforced", False) and not why:
        if definition.held_out is not None:
            return (
                f"held-out check {definition.id} failed: "
                "pytest did not report the configuration it read"
            )
        return f"check {definition.id} failed: {note[:MAX_ERROR_CHARS]}"
    if definition.held_out is not None:
        return (
            f"held-out check {definition.id} failed: "
            f"{why or 'the test process exited 0 without a complete test report'}"
        )
    if why:
        return f"check {definition.id} failed: {why}, in {note[:MAX_ERROR_CHARS]}"
    return (
        f"check {definition.id} failed: its test report is incomplete, {note[:MAX_ERROR_CHARS]}; "
        "code it runs may have exited 0 before the tests did"
    )


def _passing_log(
    definition: CheckDefinition, tree: Path, runner: CheckRunner, held_out: HeldOutFiles | None
) -> bytes | None:
    """The log of one more run of `definition`, if it passed, kept nowhere."""
    with tempfile.TemporaryDirectory() as scratch:
        log = Path(scratch) / "log"
        try:
            executed = Executed(*_execute_in(definition, tree, log, runner, held_out))
        except OverlayError:
            return None
        if executed.outcome is not CheckOutcome.PASSED:
            return None
        return read_log(log)


def run_checks(
    definitions: Sequence[CheckDefinition],
    tree: Path,
    commit: str,
    run_directory: Path,
    evidence: str,
    runner: CheckRunner = LOCAL,
    held_out: HeldOutFiles | None = None,
    candidate_programs: frozenset[str] = frozenset(),
    candidate_setups: frozenset[str] = frozenset(),
    touched: tuple[str, ...] | None = None,
    base_tree: Path | None = None,
) -> tuple[CheckRecord, ...]:
    return tuple(
        run_check(
            item,
            tree,
            commit,
            run_directory,
            evidence,
            runner,
            held_out,
            candidate_program=item.id in candidate_programs,
            candidate_setup=item.id in candidate_setups,
            touched=touched,
            base_tree=base_tree,
        )
        for item in definitions
    )
