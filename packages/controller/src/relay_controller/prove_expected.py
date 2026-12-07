"""What prove says about the tests a check is expected to run. It is advice and never changes a
classification, a strength or the exit status."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.check_result import Executed
from relay_controller.checks import CheckRunner
from relay_controller.expected_tests import ExpectedTest, expected_tests
from relay_controller.ran_tests import READERS, caution, read_log, unseen
from relay_controller.runners import Runner, recognise
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord

LABELS = {
    Runner.GO: "go test",
    Runner.CARGO: "cargo test",
    Runner.PYTEST: "pytest",
    Runner.VITEST: "vitest",
    Runner.NODE_TEST: "node --test",
}


@dataclass(frozen=True)
class Expectation:
    """The runner of a check, how many tests its trusted files list (None when its arguments
    select tests in a way the lister does not follow), and a caution when the run shows a
    listed name did not run beside others in its binary or file."""

    runner: Runner
    listed: int | None
    caution: str | None = None

    def count_note(self, check: str) -> str:
        label = LABELS[self.runner]
        if self.listed is None:
            return f"{check}: {label} selects tests the list does not follow, so none is listed"
        many = self.listed != 1
        return f"{check}: {label} is expected to run {self.listed} listed test{'s' if many else ''}"

    def notes(self, check: str) -> list[str]:
        found = [self.count_note(check)]
        if self.caution is not None:
            found.append(f"{check}: {self.caution}")
        return found


class Listing:
    """Hands each check to `runner` and, first, lists what its own tree copy is expected to
    run. The tree is the copy the check runs in, before anything has run there."""

    def __init__(
        self, runner: CheckRunner, landed: Mapping[str, Mapping[str, Path]] | None = None
    ) -> None:
        self._runner = runner
        self._landed = landed or {}
        self.expected: dict[str, tuple[ExpectedTest, ...] | None] = {}

    def list_tests(self, definition: CheckDefinition, tree: Path) -> None:
        landed: Collection[str] = self._landed.get(definition.id, {})
        self.expected[definition.id] = expected_tests(definition, tree, landed)

    def found_incomplete(self, check_id: str, note: str) -> None:
        found = getattr(self._runner, "found_incomplete", None)
        if callable(found):
            found(check_id, note)

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> Executed | tuple[CheckOutcome, int | None, str]:
        self.list_tests(definition, tree)
        return self._runner.execute(definition, tree, log)


def expectations(
    definitions: Sequence[CheckDefinition],
    listing: Listing,
    records: Sequence[CheckRecord],
    logs: Path,
) -> dict[str, Expectation]:
    """One expectation for each check that ran under a recognised runner."""
    outputs = {record.check_id: record.output for record in records}
    found: dict[str, Expectation] = {}
    for item in definitions:
        runner = recognise(item)
        if runner is Runner.UNKNOWN or item.id not in listing.expected:
            continue
        names = listing.expected[item.id]
        if names is None:
            found[item.id] = Expectation(runner, None)
            continue
        output = outputs.get(item.id)
        log = read_log(logs / output) if output and runner in READERS else None
        missing = [] if log is None else unseen(runner, names, log)
        found[item.id] = Expectation(runner, len(names), caution(runner, missing, len(names)))
    return found
