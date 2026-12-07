"""Go checks whose report is read, through the real Go image, the real scope of a check and prove."""

from pathlib import Path
from typing import Any

import pytest
from go_handoff import ASSERTION_STUB, SPEC, go_repo
from go_support import GO, HELD_OUT, toy_tree
from go_support import go_box as go_box
from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.evidence import noted
from relay_controller.prove import prove
from relay_controller.prove_report import as_table
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

pytestmark = pytest.mark.docker

UNIT = ("go", "test", "-count=1", "./...")
EXITS = 'package early\n\nimport "os"\n\nfunc init() { os.Exit(0) }\n\nfunc F() int { return 1 }\n'
NEVER = (
    'package early\n\nimport "testing"\n\nfunc TestNever(t *testing.T) { t.Fatal("not reached") }\n'
)
FORGES = """package forged

import (
	"fmt"
	"os"
)

func init() {
	fmt.Println("PASS")
	os.Exit(0)
}

func F() int { return 1 }
"""
NEVER_FORGED = NEVER.replace("package early", "package forged")
QUIET = "package quiet\n\nfunc F() int { return 1 }\n"
EXAMPLES = "package examples\n\nfunc F() int { return 1 }\n"
EXAMPLE = """package examples

import "fmt"

func ExampleF() {
	fmt.Println(F())
	// Output: 1
}
"""
PRINTS = """package printing

import (
	"fmt"
	"testing"
)

func TestPrints(t *testing.T) {
	fmt.Print("no newline")
}
"""
AFTER = """package after

import (
	"fmt"
	"os"
	"testing"
)

func TestMain(m *testing.M) {
	code := m.Run()
	fmt.Print("tail")
	os.Exit(code)
}

func TestOne(t *testing.T) {}
"""
EXIT_IN_TOY = 'package toy\n\nimport "os"\n\nfunc init() { os.Exit(0) }\n'
EXIT_IN_COMMAND = 'package main\n\nimport "os"\n\nfunc init() { os.Exit(0) }\n'


def add(tree: Path, package: str, files: dict[str, str]) -> None:
    (tree / package).mkdir()
    for name, text in files.items():
        (tree / package / name).write_text(text)


def honest_tree(tmp_path: Path) -> Path:
    tree = toy_tree(tmp_path)
    add(tree, "quiet", {"quiet.go": QUIET})
    add(tree, "examples", {"e.go": EXAMPLES, "e_test.go": EXAMPLE})
    add(tree, "printing", {"p.go": "package printing\n", "p_test.go": PRINTS})
    add(tree, "after", {"a.go": "package after\n", "a_test.go": AFTER})
    return tree


def check(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": GO,
            "argv": argv,
            "timeout_seconds": 300,
        }
        | fields
    )


def record(
    box: DockerSandbox, tree: Path, tmp_path: Path, *argv: str, **fields: object
) -> tuple[CheckRecord, Path]:
    held = {"unit": {"holdout/api_test.go": HELD_OUT / "holdout" / "api_test.go"}}
    found = run_check(
        check(*argv, **fields),
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
        held if "held_out" in fields else None,
    )
    assert found.output is not None
    return found, tmp_path / "run" / found.output


def test_a_package_init_that_exits_0_passes_and_the_stored_log_says_its_report_is_incomplete(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "early", {"early.go": EXITS, "early_test.go": NEVER})
    found, log = record(go_box, tree, tmp_path / "a", *UNIT)
    assert found.outcome is CheckOutcome.PASSED
    assert found.exit_status == 0
    assert found.detail == ""
    assert found.argv == UNIT
    assert "FAIL" not in log.read_text()
    assert noted(log) == "go test reported ok for 3 packages and its output shows PASS 2 times"


def test_the_same_exit_is_found_when_the_check_already_passes_v(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "early", {"early.go": EXITS, "early_test.go": NEVER})
    found, log = record(go_box, tree, tmp_path / "a", "go", "test", "-v", "-count=1", "./...")
    assert found.outcome is CheckOutcome.PASSED
    assert "=== RUN" in log.read_text()
    assert noted(log) is not None


def test_the_exit_is_found_in_a_held_out_check_whose_files_are_laid_over_both_runs(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    (tree / "exit.go").write_text(EXIT_IN_TOY)
    found, log = record(
        go_box,
        tree,
        tmp_path / "a",
        "go",
        "test",
        "-count=1",
        "./holdout",
        held_out="heldout/held",
        feedback_pattern=r"^--- FAIL: Test\w+",
    )
    assert found.outcome is CheckOutcome.PASSED
    assert found.detail == ""
    assert noted(log) == "go test reported ok for 1 package and its output shows PASS 0 times"
    assert not (tree / "holdout").exists()


def test_an_honest_run_over_several_packages_has_no_note(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    found, log = record(go_box, honest_tree(tmp_path / "tree"), tmp_path / "a", *UNIT)
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None
    text = log.read_text()
    assert "[no test files]" in text
    assert text.count("ok  \t") == 5


@pytest.mark.parametrize(
    "argv",
    [
        ("go", "test", "-count=1", "-run", "TestPrints", "./..."),
        ("go", "test", "-count=1", "-cover", "./..."),
        ("go", "test", "-count=1", "-v", "./..."),
        ("go", "test", "-count=1", "./printing"),
        ("go", "test", "-count=1", "-run", "NoSuchTest", "./..."),
    ],
    ids=" ".join,
)
def test_honest_runs_with_other_options_have_no_note(
    go_box: DockerSandbox, tmp_path: Path, argv: tuple[str, ...]
) -> None:
    found, log = record(go_box, honest_tree(tmp_path / "tree"), tmp_path / "a", *argv)
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_an_honest_regression_guard_and_a_listing_have_no_note(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = honest_tree(tmp_path / "tree")
    guard, log = record(go_box, tree, tmp_path / "a", *UNIT, regression_guard=True)
    assert guard.outcome is CheckOutcome.PASSED
    assert noted(log) is None
    listed, other = record(go_box, tree, tmp_path / "b", "go", "test", "-list", ".", "./...")
    assert listed.outcome is CheckOutcome.PASSED
    assert noted(other) is None


def test_known_limit_a_program_that_prints_pass_and_exits_0_is_not_caught(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "forged", {"forged.go": FORGES, "forged_test.go": NEVER_FORGED})
    found, log = record(go_box, tree, tmp_path / "a", *UNIT)
    assert found.outcome is CheckOutcome.PASSED
    assert "--- FAIL" not in log.read_text()
    assert noted(log) is None


def test_prove_shows_a_guard_that_passes_without_a_complete_report(
    go_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    guard = {
        "id": "guard",
        "argv": ["go", "test", "-count=1", "./cmd/..."],
        "timeout_seconds": 300,
        "regression_guard": True,
    }
    base_spec: dict[str, Any] = SPEC
    spec = {
        **base_spec,
        "checks": [*base_spec["checks"], guard],
        "tasks": [{**base_spec["tasks"][0], "checks": ["unit", "held", "guard"]}],
    }
    base = go_repo(repo, ASSERTION_STUB)
    base.write("cmd/shout/exit.go", EXIT_IN_COMMAND)
    base.commit("exit early in the command")
    written = write_spec_in(tmp_path / "spec", spec, HELD_OUT)
    _, handoff = handoff_of(tmp_path / "handoff", base, written)
    report = prove(handoff, tmp_path / "scratch", ContainerRunner(go_box))
    lines = {line.check: line for line in report.lines}
    assert lines["guard"].classification.value == "passes"
    assert lines["guard"].evidence == (
        "go test reported ok for 1 package and its output shows PASS 0 times"
    )
    assert lines["unit"].evidence is None
    table = as_table(report)
    assert "passes*" in table
    assert "evidence: guard: its test report is incomplete" in table
