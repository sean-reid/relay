"""Runs approved acceptance checks against a clean checkout and records what happened."""

import contextlib
import hashlib
import os
import signal
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO

from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _is_regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _target_problem(definition: CheckDefinition, tree: Path) -> str | None:
    if definition.target is None:
        return None
    target = tree / definition.target
    if not _is_regular(target) or _sha256(target) != definition.target_sha256:
        return f"target {definition.target} is missing or changed"
    return None


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _run_to(
    definition: CheckDefinition, tree: Path, sink: BinaryIO, home: str
) -> tuple[CheckOutcome, int | None, str]:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "LANG": "C.UTF-8"}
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
            f"could not start {definition.argv[0]}: {error}",
        )
    try:
        status = process.wait(timeout=definition.timeout_seconds)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        return (
            CheckOutcome.INCONCLUSIVE,
            None,
            f"timed out after {definition.timeout_seconds} seconds",
        )
    _kill_group(process)
    if status < 0:
        return CheckOutcome.INCONCLUSIVE, status, f"killed by signal {-status}"
    if status != 0:
        return CheckOutcome.FAILED, status, f"exited with status {status}"
    missing = [path for path in definition.required_outputs if not _is_regular(tree / path)]
    if missing:
        return CheckOutcome.FAILED, 0, f"missing required outputs: {', '.join(missing)}"
    return CheckOutcome.PASSED, 0, ""


def _execute(
    definition: CheckDefinition, tree: Path, log: Path
) -> tuple[CheckOutcome, int | None, str]:
    with tempfile.TemporaryDirectory() as home, log.open("wb") as sink:
        result = _run_to(definition, tree, sink, home)
        sink.flush()
        os.fsync(sink.fileno())
    return result


def run_check(
    definition: CheckDefinition, tree: Path, commit: str, run_directory: Path, evidence: str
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
        )

    if definition.adapter is not CheckAdapter.COMMAND:
        detail = f"no local verifier for the {definition.adapter.value} adapter"
        return record(CheckOutcome.ENVIRONMENT_ERROR, detail)
    problem = _target_problem(definition, tree)
    if problem:
        return record(CheckOutcome.FAILED, problem)
    relative = f"{evidence}/{definition.id}.log"
    log = run_directory / relative
    log.parent.mkdir(parents=True, exist_ok=True)
    outcome, status, detail = _execute(definition, tree, log)
    return record(outcome, detail, status, relative, _sha256(log))


def run_checks(
    definitions: Sequence[CheckDefinition],
    tree: Path,
    commit: str,
    run_directory: Path,
    evidence: str,
) -> tuple[CheckRecord, ...]:
    return tuple(run_check(item, tree, commit, run_directory, evidence) for item in definitions)
