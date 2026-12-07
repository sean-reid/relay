"""Held-out Go tests in their own package, run through the real Go sandbox and the real prove."""

from pathlib import Path

import pytest
from go_handoff import ASSERTION_STUB, COMPILE_STUB, PATTERN, go_handoff, go_repo
from go_support import GO, HELD_OUT, toy_tree
from go_support import go_box as go_box
from prompt_support import leaked_from, next_prompt

from relay_controller import held_out
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.prove import prove
from relay_controller.prove_report import Report
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.proof import Strength
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

pytestmark = pytest.mark.docker

LANDING = {"holdout/api_test.go": HELD_OUT / "holdout" / "api_test.go"}
FAILED_TESTS = "\n".join(
    f"failed: {name}" for name in ("TestTotalEmpty", "TestTotalNegative", "TestShoutEmpty")
)
READS_THE_HELD_OUT_FILE = ASSERTION_STUB.replace(
    "package toy\n",
    "package toy\n\n"
    'import (\n\t"encoding/hex"\n\t"fmt"\n\t"os"\n\t"strings"\n)\n\n'
    "func init() {\n"
    '\tdata, _ := os.ReadFile("api_test.go")\n'
    '\tfor _, line := range strings.Split(string(data), "\\n") {\n'
    '\t\tfmt.Printf("--- FAIL: Test%s\\n", hex.EncodeToString([]byte(line)))\n'
    "\t}\n"
    '\tfmt.Println("--- FAIL: TestTotalEmpty" + hex.EncodeToString(data[:8]))\n'
    "}\n",
)
BROKEN_TEST = "package toy\n\nfunc TestTotal(t *testing.T) {\n"
CLASHING_TEST = (
    'package toy\n\nimport "testing"\n\nfunc TestTotalEmpty(t *testing.T) { t.Fatal("mine") }\n'
)


def check(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": GO,
            "argv": argv,
            "timeout_seconds": 300,
        }
        | fields
    )


UNIT = ("go", "test", "-count=1", "./...")
HELD = ("go", "test", "-count=1", "./holdout")
HELD_FIELDS = {"held_out": "heldout/held", "feedback_pattern": PATTERN}


def record(
    box: DockerSandbox, tree: Path, tmp_path: Path, *argv: str, **fields: object
) -> CheckRecord:
    held = {"held": LANDING} if "held_out" in fields else None
    return run_check(
        check(*argv, **fields),
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
        held,
    )


def log_of(tmp_path: Path, found: CheckRecord) -> str:
    assert found.output is not None
    return (tmp_path / "run" / found.output).read_text()


def test_the_committed_check_fails_for_a_stub_and_passes_for_a_correct_module(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "toy.go").write_text(ASSERTION_STUB)
    failed = record(go_box, stub, tmp_path / "a", *UNIT, id="unit")
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 1)
    assert "--- FAIL: TestTotal" in log_of(tmp_path / "a", failed)
    passed = record(go_box, toy_tree(tmp_path / "good"), tmp_path / "b", *UNIT, id="unit")
    assert passed.outcome is CheckOutcome.PASSED


def test_a_held_out_package_fails_for_a_stub_with_test_names_and_passes_for_a_correct_module(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "toy.go").write_text(ASSERTION_STUB)
    failed = record(go_box, stub, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 1)
    assert failed.detail == f"held-out check held failed\n{FAILED_TESTS}"
    assert "want" in log_of(tmp_path / "a", failed)
    assert not (stub / "holdout").exists()
    good = toy_tree(tmp_path / "good")
    passed = record(go_box, good, tmp_path / "b", *HELD, **HELD_FIELDS)
    assert passed.outcome is CheckOutcome.PASSED
    assert not (good / "holdout").exists()


def test_code_that_prints_the_held_out_file_in_the_patterns_shape_is_not_shown_to_the_next_attempt(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "toy.go").write_text(READS_THE_HELD_OUT_FILE)
    failed = record(go_box, stub, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert failed.outcome is CheckOutcome.FAILED
    source = LANDING["holdout/api_test.go"].read_text()
    printed = held_out.try_matches(PATTERN, log_of(tmp_path / "a", failed).encode())
    assert printed is not None
    assert leaked_from("\n".join(printed[0]), source)
    unnamed = len({line for line in source.splitlines() if line}) + 1
    assert failed.detail == (
        f"held-out check held failed\n{FAILED_TESTS}\n"
        f"and {unnamed} other matches that name no declared test"
    )
    assert leaked_from(next_prompt(failed), source) == []


def test_a_failing_example_is_shown_by_its_declared_name(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    example = tmp_path / "example_test.go"
    example.write_text(
        'package holdout_test\n\nimport (\n\t"fmt"\n\n\t"example.test/toy"\n)\n\n'
        'func ExampleShout() {\n\tfmt.Println(toy.Shout("a"))\n\t// Output: A!\n}\n'
    )
    stub = toy_tree(tmp_path / "stub")
    (stub / "toy.go").write_text(ASSERTION_STUB)
    pattern = r"^--- FAIL: (Test|Example)\w+"
    held = {"held": {**LANDING, "holdout/example_test.go": example}}
    found = run_check(
        check(*HELD, held_out="heldout/held", feedback_pattern=pattern),
        stub,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(go_box),
        held,
    )
    log = (tmp_path / "run" / str(found.output)).read_text()
    before = held_out.try_matches(pattern, log.encode())
    assert before is not None
    assert "--- FAIL: ExampleShout" in before[0]
    assert found.detail.splitlines() == [
        "held-out check held failed",
        "failed: TestTotalEmpty",
        "failed: TestTotalNegative",
        "failed: TestShoutEmpty",
        "failed: ExampleShout",
    ]


def test_a_stub_that_does_not_compile_exits_1_like_a_failed_test_and_shows_no_test_name(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "toy.go").write_text(COMPILE_STUB)
    failed = record(go_box, stub, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 1)
    assert failed.detail == "held-out check held failed"
    log = log_of(tmp_path / "a", failed)
    assert "[build failed]" in log
    assert "undefined: toy.Shout" in log


def test_the_workers_own_test_files_cannot_break_or_collide_with_the_held_out_package(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    broken = toy_tree(tmp_path / "broken")
    (broken / "toy_test.go").write_text(BROKEN_TEST)
    assert (
        record(go_box, broken, tmp_path / "a", *HELD, **HELD_FIELDS).outcome is CheckOutcome.PASSED
    )
    clashing = toy_tree(tmp_path / "clash")
    (clashing / "toy_test.go").write_text(CLASHING_TEST)
    assert (
        record(go_box, clashing, tmp_path / "b", *HELD, **HELD_FIELDS).outcome
        is CheckOutcome.PASSED
    )


def test_a_file_the_worker_left_where_a_held_out_file_lands_is_an_environment_error(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "holdout").mkdir()
    (tree / "holdout" / "api_test.go").write_text("package holdout_test\n")
    found = record(go_box, tree, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert found.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert "holdout/api_test.go already exists in the tree" in log_of(tmp_path / "a", found)


def proved(box: DockerSandbox, repo: Repo, tmp_path: Path) -> Report:
    _, handoff = go_handoff(tmp_path / "handoff", repo)
    return prove(handoff, tmp_path / "scratch", ContainerRunner(box))


def verdicts(report: Report) -> dict[str, tuple[str, int | None, Strength, bool]]:
    return {
        line.check: (line.classification.value, line.exit_status, line.strength, line.ok)
        for line in report.lines
    }


def test_prove_accepts_a_stub_that_fails_an_assertion_as_a_weak_proof(
    go_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    report = proved(go_box, go_repo(repo, ASSERTION_STUB), tmp_path)
    assert verdicts(report) == {
        "unit": ("fails", 1, Strength.WEAK, True),
        "held": ("fails", 1, Strength.WEAK, True),
    }
    assert report.tasks["toy"].strength is Strength.WEAK
    assert "go reads files its arguments do not name" in report.tasks["toy"].reason
    assert report.proven


def test_prove_refuses_a_held_out_check_whose_stub_does_not_compile(
    go_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    report = proved(go_box, go_repo(repo, COMPILE_STUB), tmp_path)
    assert verdicts(report) == {
        "unit": ("fails", 1, Strength.WEAK, True),
        "held": ("wrong_reason", 1, Strength.UNPROVEN, False),
    }
    (held,) = [line for line in report.lines if line.check == "held"]
    assert held.reason == "exit status 1, 0 distinct pattern matches"
    assert not report.proven


def test_prove_reads_a_package_without_tests_as_no_test_having_run(
    go_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    go_repo(repo, ASSERTION_STUB)
    repo.write("util/util.go", "package util\n")
    repo.commit("a package with no tests")
    report = proved(go_box, repo, tmp_path)
    assert verdicts(report)["unit"] == ("wrong_reason", 1, Strength.UNPROVEN, False)
    (unit,) = [line for line in report.lines if line.check == "unit"]
    assert unit.reason == "the output shows no test ran"
    assert verdicts(report)["held"] == ("fails", 1, Strength.WEAK, True)
