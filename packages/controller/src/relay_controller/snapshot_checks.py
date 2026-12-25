"""Runs a snapshot check: the command on the base tree and on the candidate's, and the candidate's
outputs against the base outputs with the expected change made."""

import difflib
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.check_result import Executed, Fault, handoff_error_line
from relay_controller.checks import CheckRunner, is_regular
from relay_controller.held_out import copied, laid_over
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.snapshot import (
    STDOUT,
    SnapshotDiffError,
    expected_outputs,
    lines_of,
    normalized,
)

MAX_OUTPUT_BYTES = 8 << 20
SHOWN_DIFF_LINES = 12
LOGGED_DIFF_LINES = 400
Outputs = dict[str, bytes | None]


class OutputTooLargeError(Exception):
    """An output of a snapshot check is over the size the comparison reads."""


@dataclass(frozen=True)
class Captured:
    """How one run of the command ended and what it produced, by output name."""

    executed: Executed
    outputs: Outputs


def names_of(definition: CheckDefinition) -> tuple[str, ...]:
    return (STDOUT, *definition.snapshot_files)


def _read(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_OUTPUT_BYTES + 1)
    if len(data) > MAX_OUTPUT_BYTES:
        raise OutputTooLargeError(f"{path.name} is over {MAX_OUTPUT_BYTES >> 20} MiB")
    return data


def read_outputs(definition: CheckDefinition, tree: Path, log: Path) -> Outputs:
    """The log as stdout, and each snapshot file of `tree`, absent when it is not a regular file."""
    found: Outputs = {STDOUT: _read(log) if log.is_file() else b""}
    for name in definition.snapshot_files:
        found[name] = _read(tree / name) if is_regular(tree, name) else None
    return found


def capture(
    definition: CheckDefinition,
    tree: Path,
    runner: CheckRunner,
    files: Mapping[str, Path] | None = None,
) -> Captured:
    """Run the command on a copy of `tree`, with the check's held-out `files` laid over it, and
    read its outputs before the copy goes."""
    shown = command_files(definition, files)
    with tempfile.TemporaryDirectory() as scratch:
        log = Path(scratch) / "log"
        with laid_over(tree, shown) if shown else copied(tree) as copy:
            executed = Executed(*runner.execute(definition, copy, log))
            log.touch()
            if executed.outcome is not CheckOutcome.PASSED:
                return Captured(executed, {})
            return Captured(executed, read_outputs(definition, copy, log))


def command_files(
    definition: CheckDefinition, files: Mapping[str, Path] | None
) -> Mapping[str, Path]:
    """The held-out `files` laid over the tree a snapshot command runs in: all but the expected
    diff, which is read for the comparison and never put where the command can read it."""
    return {name: path for name, path in (files or {}).items() if name != definition.expected_diff}


def diff_text(
    definition: CheckDefinition, tree: Path | None, files: Mapping[str, Path] | None
) -> bytes | None:
    """The expected diff of the check: from its held-out files, else from `tree`."""
    name = definition.expected_diff
    if name is None:
        return None
    if definition.held_out is not None:
        found = (files or {}).get(name)
        return None if found is None else _read(found)
    if tree is None or not is_regular(tree, name):
        return None
    return _read(tree / name)


def settled(outputs: Outputs) -> Outputs:
    """`outputs` with each final newline supplied, as the comparison reads them."""
    return {name: normalized(data) for name, data in outputs.items()}


def differing(expected: Outputs, actual: Outputs) -> list[str]:
    """The outputs whose actual text is not the expected one, the final newline aside."""
    return [name for name, wanted in expected.items() if wanted != normalized(actual.get(name))]


def difference(expected: Outputs, actual: Outputs, names: Sequence[str], limit: int) -> list[str]:
    """Unified diff lines from the expected text to the actual one, for the outputs in `names`,
    at most `limit` of them."""
    rows: list[str] = []
    for name in names:
        wanted = [line.decode(errors="replace") for line in lines_of(expected.get(name))]
        given = [line.decode(errors="replace") for line in lines_of(actual.get(name))]
        rows += list(
            difflib.unified_diff(
                wanted, given, f"expected {name}", f"actual {name}", lineterm="", n=1
            )
        )
    if len(rows) > limit:
        return [*rows[:limit], f"... {len(rows) - limit} more lines"]
    return rows


class SnapshotRunner:
    """Runs a snapshot check for `run_check`: the command in the tree it is given, the candidate's,
    then on `base`, and a pass only when the candidate's outputs are the base's changed as the
    expected diff says. A fault of the handoff, such as a diff that does not apply or a base run
    that cannot start or set up, is a handoff error and blocks the task. A base run that times
    out or is killed is inconclusive and never the candidate's failure, so the checks rerun as an
    infrastructure retry. A sandbox fault of the base run passes through unchanged."""

    def __init__(self, runner: CheckRunner, base: Path, files: Mapping[str, Path] | None) -> None:
        self._runner = runner
        self._base = base
        self._files = files
        self.isolated = bool(getattr(runner, "isolated", False))

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        ran = Executed(*self._runner.execute(definition, tree, log))
        if ran.outcome is not CheckOutcome.PASSED:
            return ran
        try:
            actual = read_outputs(definition, tree, log)
        except OutputTooLargeError as error:
            return Executed(CheckOutcome.FAILED, 0, f"an output is too large to compare: {error}")
        try:
            base = capture(definition, self._base, self._runner, self._files)
            diff = diff_text(definition, self._base, self._files)
        except OutputTooLargeError as error:
            return _handoff(f"an output of the base tree is too large to compare: {error}")
        if base.executed.outcome is not CheckOutcome.PASSED:
            if base.executed.outcome is CheckOutcome.FAILED and base.executed.fault is None:
                return _handoff(
                    f"the command did not pass on the base tree: {base.executed.detail}"
                )
            if base.executed.fault in BASE_HANDOFF_FAULTS:
                return _handoff(f"the command failed on the base tree: {base.executed.detail}")
            if base.executed.fault in BASE_LOAD_FAULTS:
                return _unfinished(base.executed)
            return base.executed
        if diff is None:
            return _handoff(f"the expected diff {definition.expected_diff} is missing")
        try:
            expected = expected_outputs(base.outputs, diff, names_of(definition))
        except SnapshotDiffError as error:
            return _handoff(str(error))
        wrong = differing(expected, actual)
        if not wrong:
            return Executed(CheckOutcome.PASSED, 0, "")
        rows = difference(expected, actual, wrong, LOGGED_DIFF_LINES)
        with log.open("a", encoding="utf-8") as sink:
            sink.write("\nrelay: expected against actual\n" + "\n".join(rows) + "\n")
        shown = difference(expected, actual, wrong, SHOWN_DIFF_LINES)
        said = f"the output differs from the expected change in {', '.join(wrong)}"
        return Executed(CheckOutcome.FAILED, 0, "\n".join([said, *shown]))


BASE_TIMED_OUT = "the command timed out on the base tree: "
BASE_KILLED = "the command was killed on the base tree: "
BASE_HANDOFF_FAULTS = frozenset({Fault.UNSTARTABLE, Fault.SETUP})
BASE_LOAD_FAULTS = frozenset({Fault.TIMED_OUT, Fault.SIGNALLED})


def _unfinished(executed: Executed) -> Executed:
    """A base run cut short by its limit or a signal, which the candidate's identical run did not
    suffer: no fault, so nothing blames the worker, and inconclusive, so the checks rerun."""
    said = BASE_TIMED_OUT if executed.fault is Fault.TIMED_OUT else BASE_KILLED
    return Executed(CheckOutcome.INCONCLUSIVE, executed.status, said + executed.detail)


def is_base_cut_short(detail: str) -> bool:
    """Whether a stored detail says a snapshot check's run on the base tree timed out or was
    killed, which is not the candidate's doing."""
    return detail.startswith((BASE_TIMED_OUT, BASE_KILLED))


def _handoff(detail: str) -> Executed:
    return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, handoff_error_line(detail), Fault.HANDOFF)
