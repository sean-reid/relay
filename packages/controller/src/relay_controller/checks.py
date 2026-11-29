"""Runs approved acceptance checks against a clean checkout and records what happened."""

import contextlib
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

from relay_controller.held_out import (
    HeldOutFiles,
    OverlayError,
    laid_over,
    limited_feedback,
    read_scanned,
    unavailable,
)
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _is_regular(tree: Path, relative: str) -> bool:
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
    if not _is_regular(tree, definition.target) or _sha256(target) != definition.target_sha256:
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


def _run_to(
    definition: CheckDefinition, tree: Path, sink: BinaryIO, home: str, scratch: str
) -> tuple[CheckOutcome, int | None, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": home,
        "TMPDIR": scratch,
        "LANG": "C.UTF-8",
        "GIT_CEILING_DIRECTORIES": str(tree.parent),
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
        return (
            CheckOutcome.ENVIRONMENT_ERROR,
            None,
            _start_failure(definition.argv[0], env["PATH"], error),
        )
    try:
        exited = _exited(process, definition.timeout_seconds)
    except BaseException:
        _kill_group(process)
        raise
    if not exited:
        _kill_group(process)
        return (
            CheckOutcome.INCONCLUSIVE,
            None,
            f"timed out after {definition.timeout_seconds} seconds",
        )
    status = _kill_group(process)
    if status < 0:
        return CheckOutcome.INCONCLUSIVE, status, f"killed by signal {-status}"
    if status != 0:
        return CheckOutcome.FAILED, status, f"exited with status {status}"
    missing = [path for path in definition.required_outputs if not _is_regular(tree, path)]
    if missing:
        return CheckOutcome.FAILED, 0, f"missing required outputs: {', '.join(missing)}"
    return CheckOutcome.PASSED, 0, ""


def _execute(
    definition: CheckDefinition, tree: Path, log: Path
) -> tuple[CheckOutcome, int | None, str]:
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
    ) -> tuple[CheckOutcome, int | None, str]:
        """Run the check in `tree`, write its output to `log`, and say what happened."""
        ...


class LocalRunner:
    """A process on this machine with the controller's own user and network."""

    isolated = False

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> tuple[CheckOutcome, int | None, str]:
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
) -> CheckRecord:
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

    if definition.adapter is not CheckAdapter.COMMAND:
        detail = f"no local verifier for the {definition.adapter.value} adapter"
        return record(CheckOutcome.ENVIRONMENT_ERROR, detail)
    problem = _target_problem(definition, tree)
    if problem:
        if definition.held_out is None:
            return record(CheckOutcome.FAILED, problem)
        return record(CheckOutcome.FAILED, limited_feedback(definition.id, None, b""))
    relative = f"{evidence}/{definition.id}.log"
    log = run_directory / relative
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        outcome, status, detail = _execute_in(definition, tree, log, runner, held_out)
    except OverlayError as error:
        with log.open("a", encoding="utf-8") as sink:
            sink.write(f"relay: the held-out files could not be laid over the tree: {error}\n")
        detail = unavailable(definition.id, CheckOutcome.ENVIRONMENT_ERROR, "")
        return record(CheckOutcome.ENVIRONMENT_ERROR, detail, None, relative, _sha256(log))
    candidate_fault = _candidate_fault(definition, outcome, status, detail)
    if definition.held_out is not None and outcome is not CheckOutcome.PASSED:
        if outcome is CheckOutcome.FAILED:
            shown = limited_feedback(definition.id, definition.feedback_pattern, read_scanned(log))
        else:
            shown = unavailable(definition.id, outcome, detail)
        with log.open("a", encoding="utf-8") as sink:
            sink.write(f"relay: {detail}\n")
        detail = shown
        if candidate_fault is not None:
            outcome = CheckOutcome.FAILED
    elif candidate_fault is not None:
        outcome, detail = CheckOutcome.FAILED, candidate_fault
    return record(outcome, detail, status, relative, _sha256(log))


def _candidate_fault(
    definition: CheckDefinition, outcome: CheckOutcome, status: int | None, detail: str
) -> str | None:
    """The worker's line for a check that ran out of time, was killed, or whose program the
    candidate's own tree lost: each is the candidate's failure, not the machine's."""
    if outcome is CheckOutcome.INCONCLUSIVE and detail.startswith("timed out"):
        return f"{definition.id} {detail}"
    if outcome is CheckOutcome.INCONCLUSIVE and status is not None and status < 0:
        return f"{definition.id} was stopped by signal {-status}"
    program = definition.argv[0]
    in_tree = "/" in program and not program.startswith("/")
    if (
        outcome is CheckOutcome.ENVIRONMENT_ERROR
        and in_tree
        and detail.startswith("could not start")
    ):
        return f"{definition.id} could not be started: its program is missing or not executable"
    return None


def _execute_in(
    definition: CheckDefinition,
    tree: Path,
    log: Path,
    runner: CheckRunner,
    held_out: HeldOutFiles | None,
) -> tuple[CheckOutcome, int | None, str]:
    if definition.held_out is None:
        return runner.execute(definition, tree, log)
    files = (held_out or {}).get(definition.id)
    if not files:
        raise OverlayError("no held-out files were given")
    with laid_over(tree, files) as copy:
        return runner.execute(definition, copy, log)


def run_checks(
    definitions: Sequence[CheckDefinition],
    tree: Path,
    commit: str,
    run_directory: Path,
    evidence: str,
    runner: CheckRunner = LOCAL,
    held_out: HeldOutFiles | None = None,
) -> tuple[CheckRecord, ...]:
    return tuple(
        run_check(item, tree, commit, run_directory, evidence, runner, held_out)
        for item in definitions
    )
