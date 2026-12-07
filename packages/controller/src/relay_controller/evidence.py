"""Whether a check that passed on its exit status also has the test runner's own report.

A test binary whose task code exits 0 before the harness starts passes `go test` and `cargo
test` with no report, and a pytest process that exits 0 on import passes with none. The judgment
is made only where the report can be read with certainty: an unknown runner, an option that
changes the output, or a log that was cut give none. `node --test` reports a file that exits 0 at
load exactly as an empty one, so it is judged only against the tests its trusted files declare.
"""

import contextlib
import os
import re
from collections.abc import Callable, Mapping
from enum import StrEnum
from pathlib import Path

from relay_controller import evidence_cargo, evidence_go, evidence_node, evidence_pytest
from relay_controller.cargo_harness import harness_off
from relay_controller.ran_tests import read_log
from relay_controller.runners import Runner, invocation
from relay_domain.acceptance import CheckDefinition

MODE_ENV = "RELAY_EVIDENCE"
NOTE_PREFIX = "relay: evidence: "
NOTE_CHARS = 500
HELP = (
    "RELAY_EVIDENCE=off|warn (default warn) notes in a passed go test, cargo test, pytest or "
    "node --test check's stored log that its test report is incomplete"
)
CUT = re.compile(r"\[relay: log cut after \d+ bytes\]\s*\Z")


class Mode(StrEnum):
    OFF = "off"
    WARN = "warn"


DEFAULT = Mode.WARN


def mode(environ: Mapping[str, str] | None = None) -> Mode:
    """The mode `RELAY_EVIDENCE` names, `warn` when it is unset or empty."""
    wanted = (os.environ if environ is None else environ).get(MODE_ENV, "")
    if not wanted:
        return DEFAULT
    try:
        return Mode(wanted)
    except ValueError:
        choices = ", ".join(item.value for item in Mode)
        raise ValueError(f"{MODE_ENV}={wanted!r} is not one of {choices}") from None


def _text(data: bytes | None) -> str | None:
    """The log as text, or None when it is missing, too long to read, or was cut."""
    if data is None or CUT.search(data[-200:].decode(errors="replace")):
        return None
    return data.decode(errors="replace")


def incomplete(
    definition: CheckDefinition,
    tree: Path,
    log: Path,
    again: Callable[[CheckDefinition], bytes | None],
    files: Mapping[str, Path] | None = None,
) -> str | None:
    """Why the report of a check that passed is incomplete, or None when it is complete or
    cannot be judged. `again` runs a definition once more and returns the log of the run if it
    passed; `go test` prints PASS for a package only under -v, so a run without it is repeated
    with it, and a pytest log with no closing line is settled by a second run that writes a junit
    file. A `node --test` log is read against the tests of the check's protected and held-out
    files, `files` being the held-out ones. The stored log is left as the first run wrote it."""
    found = invocation(definition)
    if found.runner is Runner.GO:
        reads = evidence_go.verbose(found.args)
        if reads is None:
            return None
        if reads:
            text = _text(read_log(log))
        else:
            argv = evidence_go.with_verbose(definition.argv)
            text = _text(again(definition.model_copy(update={"argv": argv})))
        return None if text is None else evidence_go.incomplete(text)
    if found.runner is Runner.CARGO:
        exempt = harness_off(tree, definition.protected_paths)
        if not evidence_cargo.known(found.args) or exempt is None:
            return None
        text = _text(read_log(log))
        return None if text is None else evidence_cargo.incomplete(text, exempt)
    if found.runner is Runner.PYTEST:
        args = evidence_pytest.arguments(definition.argv)
        if args is None or not evidence_pytest.known(args):
            return None
        text = _text(read_log(log))
        if text is None or evidence_pytest.closed(text):
            return None
        argv = evidence_pytest.with_junit(definition.argv)
        repeated = _text(again(definition.model_copy(update={"argv": argv})))
        return None if repeated is None else evidence_pytest.incomplete(repeated)
    if found.runner is Runner.NODE_TEST and evidence_node.known(found.args):
        text = _text(read_log(log))
        expected = (
            evidence_node.listed(definition, tree, files)
            if text and evidence_node.accounted(text)
            else None
        )
        return evidence_node.incomplete(text, expected) if text and expected else None
    return None


def runs(definition: CheckDefinition) -> int:
    """How many times a check may run: twice when a passing `go test` without -v or a passing
    pytest is run again to read its report, else once. Every bound on a check's time counts this."""
    if mode() is Mode.OFF:
        return 1
    found = invocation(definition)
    if found.runner is Runner.GO and evidence_go.verbose(found.args) is False:
        return 2
    if found.runner is Runner.PYTEST:
        args = evidence_pytest.arguments(definition.argv)
        if args is not None and evidence_pytest.known(args):
            return 2
    return 1


def append_note(log: Path, note: str) -> None:
    """Add the note as the last line of the stored log; a failed write leaves the log as it was."""
    with log.open("ab+") as sink:
        size = sink.seek(0, os.SEEK_END)
        lead = b""
        if size:
            sink.seek(-1, os.SEEK_END)
            lead = b"" if sink.read(1) == b"\n" else b"\n"
        try:
            sink.write(lead + f"{NOTE_PREFIX}{note[:NOTE_CHARS]}\n".encode())
            sink.flush()
        except BaseException:
            with contextlib.suppress(OSError):
                sink.truncate(size)
            raise
