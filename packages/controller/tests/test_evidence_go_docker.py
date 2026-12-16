"""Go checks whose report is read, through the real Go image, the real scope of a check and prove."""

import copy
from pathlib import Path
from typing import Any

import pytest
from evidence_support import noted, refused
from go_handoff import ASSERTION_STUB, SPEC, go_repo
from go_support import GO, HELD_OUT, toy_tree
from go_support import go_box as go_box
from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.prove import prove
from relay_controller.prove_report import as_table
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

pytestmark = pytest.mark.docker

UNIT = ("go", "test", "-count=1", "./...")
TESTS_PROTECTED = ["**/*_test.go"]
SKIPPING_MAIN = """package skipping

import (
	"os"
	"testing"
)

func TestMain(m *testing.M) {
	if os.Getenv("NEEDS_A_DATABASE") == "" {
		os.Exit(0)
	}
	os.Exit(m.Run())
}

func TestNeedsIt(t *testing.T) { t.Fatal("not reached") }
"""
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


def test_a_package_init_that_exits_0_fails_the_check_when_the_test_files_are_protected(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "early", {"early.go": EXITS, "early_test.go": NEVER})
    found, log = record(go_box, tree, tmp_path / "a", *UNIT, protected_paths=TESTS_PROTECTED)
    assert found.outcome is CheckOutcome.FAILED
    assert found.exit_status == 0
    assert found.argv == UNIT
    assert found.detail == (
        "check unit failed: its test report is incomplete, go test reported ok for 3 packages "
        "and its output shows PASS 2 times; code it runs may have exited 0 before the tests did"
    )
    assert "--- FAIL" not in log.read_text()
    assert refused(log)
    assert noted(log) == "go test reported ok for 3 packages and its output shows PASS 2 times"


def test_the_same_exit_only_warns_when_the_task_may_write_test_files(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "early", {"early.go": EXITS, "early_test.go": NEVER})
    found, log = record(go_box, tree, tmp_path / "a", *UNIT)
    assert found.outcome is CheckOutcome.PASSED
    assert found.detail == ""
    assert not refused(log)
    assert noted(log) == "go test reported ok for 3 packages and its output shows PASS 2 times"


def test_a_test_main_that_skips_its_package_in_a_file_the_task_may_write_fails(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "skipping", {"skipping.go": "package skipping\n", "main_test.go": SKIPPING_MAIN})
    found, log = record(go_box, tree, tmp_path / "a", *UNIT)
    assert found.outcome is CheckOutcome.FAILED
    assert refused(log)
    note = noted(log)
    assert note is not None
    assert "has a TestMain in a file the task may write, which can leave early" in note


def test_a_handoff_that_leaves_a_skipping_test_main_writable_fails_the_check_it_made(
    go_box: DockerSandbox, tmp_path: Path, repo: Repo
) -> None:
    repo = go_repo(repo)
    add(repo.root, "skipping", {"skipping.go": "package skipping\n", "main_test.go": SKIPPING_MAIN})
    repo.commit("add a package that skips")
    spec: dict[str, Any] = copy.deepcopy(SPEC)
    spec["checks"][0]["protected_paths"] = ["go.mod"]
    spec["tasks"][0]["checks"] = ["unit"]
    _, handoff = handoff_of(tmp_path, repo, write_spec_in(tmp_path / "spec", spec, HELD_OUT))
    unit = next(item for item in handoff.acceptance.checks if item.id == "unit")
    found = run_check(
        unit, repo.root, "c" * 40, tmp_path / "run", "evidence", ContainerRunner(go_box)
    )
    assert found.outcome is CheckOutcome.FAILED
    assert found.output is not None
    assert refused(tmp_path / "run" / found.output)


def test_a_test_main_that_skips_its_package_in_a_protected_file_has_no_note(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "skipping", {"skipping.go": "package skipping\n", "main_test.go": SKIPPING_MAIN})
    found, log = record(go_box, tree, tmp_path / "a", *UNIT, protected_paths=TESTS_PROTECTED)
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_the_same_exit_is_found_when_the_check_already_passes_v(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    add(tree, "early", {"early.go": EXITS, "early_test.go": NEVER})
    found, log = record(
        go_box,
        tree,
        tmp_path / "a",
        "go",
        "test",
        "-v",
        "-count=1",
        "./...",
        protected_paths=TESTS_PROTECTED,
    )
    assert found.outcome is CheckOutcome.FAILED
    assert "=== RUN" in log.read_text()
    assert refused(log)


def test_the_exit_fails_a_held_out_check_whose_files_are_laid_over_both_runs(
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
        protected_paths=TESTS_PROTECTED,
    )
    assert found.outcome is CheckOutcome.FAILED
    assert found.detail == (
        "held-out check unit failed: the test process exited 0 without a complete test report"
    )
    assert noted(log) == "go test reported ok for 1 package and its output shows PASS 0 times"
    assert not (tree / "holdout").exists()


def test_an_honest_run_over_several_packages_has_no_note(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    found, log = record(
        go_box,
        honest_tree(tmp_path / "tree"),
        tmp_path / "a",
        *UNIT,
        protected_paths=TESTS_PROTECTED,
    )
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
    found, log = record(
        go_box,
        honest_tree(tmp_path / "tree"),
        tmp_path / "a",
        *argv,
        protected_paths=TESTS_PROTECTED,
    )
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_an_honest_regression_guard_and_a_listing_have_no_note(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = honest_tree(tmp_path / "tree")
    guard, log = record(
        go_box, tree, tmp_path / "a", *UNIT, regression_guard=True, protected_paths=TESTS_PROTECTED
    )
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
    found, log = record(go_box, tree, tmp_path / "a", *UNIT, protected_paths=TESTS_PROTECTED)
    assert found.outcome is CheckOutcome.PASSED
    assert "--- FAIL" not in log.read_text()
    assert noted(log) is None


def test_prove_shows_a_guard_that_fails_for_want_of_a_complete_report(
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
    assert lines["guard"].classification.value == "wrong_reason"
    assert lines["guard"].caution is not None
    assert "go test reported ok for 1 package and its output shows PASS 0 times" in (
        lines["guard"].caution
    )
    assert lines["unit"].caution is None
    table = as_table(report)
    assert "wrong_reason" in table
    assert "* guard: check guard failed: its test report is incomplete" in table
