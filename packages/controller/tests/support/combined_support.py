"""A snapshot check whose run on the base tree can be cut in the combined check."""

from pathlib import Path
from typing import Any

from prove_support import replace

from relay_controller.check_result import Executed
from relay_controller.checks import LOCAL
from relay_domain.acceptance import CheckDefinition
from repo_fixture import Repo

DIFF = "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n+reach(start) lists every state reachable from start\n"


class CombinedBase:
    """The local runner, except that in the combined check each run of the snapshot check on the
    base tree ends as the next of `results` says, or as it really does once they have run out."""

    def __init__(self, *results: Executed | None) -> None:
        self.results = list(results)
        self.base_next = False
        self.combined = 0

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Any:
        if definition.expected_diff is None:
            return LOCAL.execute(definition, tree, log)
        if log.parent.name == "combined":
            self.base_next = True
            self.combined += 1
            return LOCAL.execute(definition, tree, log)
        base, self.base_next = self.base_next, False
        found = self.results.pop(0) if base and self.results else None
        if found is None:
            return LOCAL.execute(definition, tree, log)
        log.touch()
        return found


def add_expected_diff(repo: Repo) -> None:
    repo.write("expected.diff", DIFF)
    repo.commit("add the expected diff")


def acceptance(checks: dict[str, Any], argv: tuple[str, ...] = ("cat", "src/api.txt")) -> None:
    """Make the slice's reach check a snapshot check of what `argv` prints."""
    checks["schema_version"] = "1.2"
    replace(
        checks,
        "api-has-reach",
        adapter="snapshot",
        argv=list(argv),
        expected_diff="expected.diff",
        protected_paths=["expected.diff"],
    )
