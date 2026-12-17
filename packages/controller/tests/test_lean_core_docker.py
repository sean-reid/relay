"""Lean code checks in lean@4.37.0, run through the real image built without Mathlib."""

from pathlib import Path

import pytest

from relay_controller.checks import run_check
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import LEAN_CORE

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

DEFS = "def double (n : Nat) : Nat := n + n\n"
HEAD = "import RelayTest\nimport Lean\nimport LeanExport\nimport Lib.Defs\n\nopen RelayTest\n\n"
VERSION = 'test "the toolchain" := expectEq Lean.versionString "4.37.0"\n'
DOUBLES = 'test "double doubles" := expectEq (double 2) 4\n'
WRONG = 'test "double is triple" := expectEq (double 2) 6\n'


@pytest.fixture(scope="module")
def boxes(lean_sandboxes: Sandboxes) -> Sandboxes:
    lean_sandboxes.ready([LEAN_CORE])
    return lean_sandboxes


def judged(
    boxes: Sandboxes, tmp_path: Path, program: str, files: dict[str, str]
) -> tuple[CheckOutcome, str]:
    tree = tmp_path / "tree"
    for name, text in {"Lib/Defs.lean": DEFS, **files}.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": LEAN_CORE,
            "argv": (program, *files),
            "timeout_seconds": 600,
        }
    )
    record = run_check(
        check,
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(boxes),
    )
    assert record.output is not None
    return record.outcome, (tmp_path / "run" / record.output).read_text(errors="replace")


def test_a_passing_test_runs_on_lean_4_37_0_and_imports_the_exporter(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    files = {"tests/Defs.lean": HEAD + VERSION + DOUBLES}
    outcome, log = judged(boxes, tmp_path, "relay-lean-test", files)
    assert outcome is CheckOutcome.PASSED, log
    assert '"passed": true' in log
    assert '"passed": false' not in log


def test_a_failing_test_fails_the_check(boxes: Sandboxes, tmp_path: Path) -> None:
    outcome, log = judged(
        boxes, tmp_path, "relay-lean-test", {"tests/Defs.lean": HEAD + DOUBLES + WRONG}
    )
    assert outcome is CheckOutcome.FAILED
    assert "expected 6, got 4" in log


def test_mathlib_is_not_there(boxes: Sandboxes, tmp_path: Path) -> None:
    outcome, log = judged(
        boxes, tmp_path, "relay-lean-compile", {"Lib/Uses.lean": "import Mathlib\n"}
    )
    assert outcome is CheckOutcome.FAILED
    assert "unknown module prefix 'Mathlib'" in log
