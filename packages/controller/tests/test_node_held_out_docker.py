"""Held-out vitest and node:test files under test/held, run through the real Node sandbox and prove."""

import re
from pathlib import Path

import pytest
from node_handoff import ASSERTION_STUB, PATTERN, SYNTAX_STUB, node_handoff, node_repo
from node_support import HELD_OUT, NODE, digest_of, toy_tree
from node_support import node_box as node_box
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

VITEST_FILE = "test/held/holdout.test.ts"
NODE_FILE = "test/held/holdout.node.ts"
LANDING = {VITEST_FILE: HELD_OUT / VITEST_FILE}
NODE_LANDING = {NODE_FILE: HELD_OUT / NODE_FILE}
CROSS = chr(0x2716)
NODE_PATTERN = rf"^{CROSS} (?!\S+\.[cm]?[jt]sx? \().+?(?= \([0-9.]+m?s\)$)"
TESTS = ("total of nothing is zero", "total counts negatives", "shout of nothing is a bang")
VITEST_FAILED = [f"failed: {VITEST_FILE} > {name}" for name in TESTS]
NODE_FAILED = [f"failed: {name}" for name in TESTS]


def reads(file: str, shape: str) -> str:
    """The stub, with a top-level loop that prints each line of the held-out file in `shape`."""
    return (
        'import { readFileSync } from "node:fs";\n'
        f'for (const line of readFileSync("{file}", "utf8").split("\\n")) {{\n'
        f"  console.log(`{shape}`);\n"
        "}\n" + ASSERTION_STUB
    )


UNIT = ("npx", "vitest", "run")
HELD = ("npx", "vitest", "run", VITEST_FILE)
HELD_NODE = ("node", "--test", NODE_FILE)
BROKEN_TEST = 'import { it } from "vitest";\n\nit("broken", () => {\n'


def check(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": argv,
            "timeout_seconds": 600,
        }
        | fields
    )


def record(
    box: DockerSandbox, tree: Path, tmp_path: Path, *argv: str, **fields: object
) -> CheckRecord:
    landing = NODE_LANDING if argv == HELD_NODE else LANDING
    held = {"held": landing} if "held_out" in fields else None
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


def stubbed(tmp_path: Path, lib: str) -> Path:
    tree = toy_tree(tmp_path)
    (tree / "src" / "lib.ts").write_text(lib)
    return tree


def test_the_committed_check_fails_for_a_stub_and_passes_for_a_correct_project(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    failed = record(node_box, stubbed(tmp_path / "stub", ASSERTION_STUB), tmp_path / "a", *UNIT)
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 1)
    assert "FAIL  test/lib.test.ts > lib > adds" in log_of(tmp_path / "a", failed)
    passed = record(node_box, toy_tree(tmp_path / "good"), tmp_path / "b", *UNIT)
    assert passed.outcome is CheckOutcome.PASSED


@pytest.mark.parametrize(
    ("argv", "pattern", "shown"),
    [(HELD, PATTERN, VITEST_FAILED), (HELD_NODE, NODE_PATTERN, NODE_FAILED)],
    ids=["vitest", "node --test"],
)
def test_a_held_out_test_fails_for_a_stub_with_test_names_and_passes_for_a_correct_project(
    node_box: DockerSandbox,
    tmp_path: Path,
    argv: tuple[str, ...],
    pattern: str,
    shown: list[str],
) -> None:
    fields = {"held_out": "held", "feedback_pattern": pattern}
    stub = stubbed(tmp_path / "stub", ASSERTION_STUB)
    before = digest_of(stub)
    failed = record(node_box, stub, tmp_path / "a", *argv, **fields)
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 1)
    assert failed.detail is not None
    assert failed.detail.splitlines()[0] == "held-out check held failed"
    assert sorted(failed.detail.splitlines()[1:]) == sorted(shown)
    assert digest_of(stub) == before
    good = toy_tree(tmp_path / "good")
    passed = record(node_box, good, tmp_path / "b", *argv, **fields)
    assert passed.outcome is CheckOutcome.PASSED
    assert not (good / "test" / "held").exists()


@pytest.mark.parametrize(
    ("argv", "pattern", "file", "shape", "shown"),
    [
        (HELD, PATTERN, VITEST_FILE, f"FAIL  {VITEST_FILE} > " + "${line}", VITEST_FAILED),
        (HELD_NODE, NODE_PATTERN, NODE_FILE, f"{CROSS} " + "${line} (1.5ms)", NODE_FAILED),
    ],
    ids=["vitest", "node --test"],
)
def test_code_that_prints_the_held_out_file_in_the_patterns_shape_is_not_shown_to_the_next_attempt(
    node_box: DockerSandbox,
    tmp_path: Path,
    argv: tuple[str, ...],
    pattern: str,
    file: str,
    shape: str,
    shown: list[str],
) -> None:
    fields = {"held_out": "held", "feedback_pattern": pattern}
    failed = record(
        node_box, stubbed(tmp_path / "stub", reads(file, shape)), tmp_path / "a", *argv, **fields
    )
    assert failed.outcome is CheckOutcome.FAILED
    source = (HELD_OUT / file).read_text()
    printed = held_out.try_matches(pattern, log_of(tmp_path / "a", failed).encode())
    assert printed is not None
    assert leaked_from("\n".join(printed[0]), source)
    assert failed.detail is not None
    assert failed.detail.splitlines()[0] == "held-out check held failed"
    lines = failed.detail.splitlines()
    assert lines[1:4] == shown
    assert re.fullmatch(r"and (\d+|more than 20) other matches not tied to a test name", lines[4])
    assert len(lines) == 5
    assert leaked_from(next_prompt(failed), source) == []


@pytest.mark.parametrize("argv", [HELD, HELD_NODE], ids=["vitest", "node --test"])
def test_a_stub_that_does_not_parse_exits_1_like_a_failed_test_and_shows_no_test_name(
    node_box: DockerSandbox, tmp_path: Path, argv: tuple[str, ...]
) -> None:
    pattern = PATTERN if argv == HELD else NODE_PATTERN
    fields = {"held_out": "held", "feedback_pattern": pattern}
    failed = record(
        node_box, stubbed(tmp_path / "stub", SYNTAX_STUB), tmp_path / "a", *argv, **fields
    )
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 1)
    assert failed.detail == "held-out check held failed"
    log = log_of(tmp_path / "a", failed)
    assert "Expected" in log
    assert "> total" not in log


def test_the_workers_own_broken_test_file_cannot_break_the_held_out_target(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    broken = toy_tree(tmp_path / "broken")
    (broken / "test" / "lib.test.ts").write_text(BROKEN_TEST)
    fields = {"held_out": "held", "feedback_pattern": PATTERN}
    found = record(node_box, broken, tmp_path / "a", *HELD, **fields)
    assert found.outcome is CheckOutcome.PASSED


def test_a_file_the_worker_left_where_a_held_out_file_lands_is_an_environment_error(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "test" / "held").mkdir()
    (tree / VITEST_FILE).write_text('import { it } from "vitest";\n\nit("mine", () => {});\n')
    found = record(node_box, tree, tmp_path / "a", *HELD, held_out="held")
    assert found.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert f"{VITEST_FILE} already exists in the tree" in log_of(tmp_path / "a", found)


def proved(box: DockerSandbox, repo: Repo, tmp_path: Path) -> Report:
    _, handoff = node_handoff(tmp_path / "handoff", repo)
    return prove(handoff, tmp_path / "scratch", ContainerRunner(box))


def verdicts(report: Report) -> dict[str, tuple[str, int | None, Strength, bool]]:
    return {
        line.check: (line.classification.value, line.exit_status, line.strength, line.ok)
        for line in report.lines
    }


def test_prove_accepts_a_stub_that_fails_an_assertion_as_a_weak_proof(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    report = proved(node_box, node_repo(repo, ASSERTION_STUB, fetched=True), tmp_path)
    assert verdicts(report) == {
        "unit": ("fails", 1, Strength.WEAK, True),
        "held": ("fails", 1, Strength.WEAK, True),
    }
    assert report.tasks["toy"].strength is Strength.WEAK
    assert "npx reads files its arguments do not name" in report.tasks["toy"].reason
    assert report.proven


@pytest.mark.parametrize(
    "lib", [SYNTAX_STUB, 'import "no-such-package";\n' + ASSERTION_STUB], ids=["syntax", "package"]
)
def test_prove_refuses_a_check_whose_runner_never_got_as_far_as_a_test(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path, lib: str
) -> None:
    report = proved(node_box, node_repo(repo, lib, fetched=True), tmp_path)
    assert verdicts(report) == {
        "unit": ("wrong_reason", 1, Strength.UNPROVEN, False),
        "held": ("wrong_reason", 1, Strength.UNPROVEN, False),
    }
    (held,) = [line for line in report.lines if line.check == "held"]
    assert held.reason == "exit status 1, 0 distinct pattern matches"
    (unit,) = [line for line in report.lines if line.check == "unit"]
    assert unit.reason == "the runner did not get as far as running a test"
    assert not report.proven


EACH_FILE = "test/held/each.test.ts"
EACH = (
    'import { describe, expect, it, test } from "vitest";\n'
    'import { total } from "../../src/lib.ts";\n\n'
    'test.each([[[1], 2], [[2], 3]])("sums %j to %i", (xs, want) => {\n'
    "  expect(total(xs)).toBe(want + 10);\n});\n\n"
    'it.each`\n  xs | want\n  ${[4]} | ${5}\n`("tagged $want", ({ xs, want }) => {\n'
    "  expect(total(xs)).toBe(want + 10);\n});\n\n"
    'describe.each([1, 2])("group %i", (n) => {\n'
    '  it("fails", () => {\n    expect(total([n])).toBe(100);\n  });\n});\n'
)
SUBTEST_FILE = "test/held/sub.node.ts"
SUBTEST = (
    'import assert from "node:assert/strict";\n'
    'import { test } from "node:test";\n'
    'import { total } from "../../src/lib.ts";\n\n'
    'test("parent", async (t) => {\n'
    '  await t.test("child fails", () => {\n    assert.equal(total([]), 0);\n  });\n});\n'
)


def run_held(
    box: DockerSandbox, tmp_path: Path, argv: tuple[str, ...], file: str, text: str, pattern: str
) -> tuple[CheckRecord, str]:
    stored = tmp_path / "stored"
    stored.write_text(text)
    found = run_check(
        check(*argv, held_out="held", feedback_pattern=pattern),
        stubbed(tmp_path / "stub", ASSERTION_STUB),
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
        {"held": {file: stored}},
    )
    assert found.outcome is CheckOutcome.FAILED
    return found, log_of(tmp_path, found)


def test_vitest_tables_are_shown_by_their_titles_as_declared(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    found, log = run_held(
        node_box, tmp_path, ("npx", "vitest", "run", EACH_FILE), EACH_FILE, EACH, PATTERN
    )
    before = held_out.try_matches(PATTERN, log.encode())
    assert before is not None
    assert sorted(before[0]) == [
        f"FAIL  {EACH_FILE} > group 1 > fails",
        f"FAIL  {EACH_FILE} > group 2 > fails",
        f"FAIL  {EACH_FILE} > sums [1] to 2",
        f"FAIL  {EACH_FILE} > sums [2] to 3",
        f"FAIL  {EACH_FILE} > tagged 5",
    ]
    assert found.detail.splitlines() == [
        "held-out check held failed",
        f"failed: {EACH_FILE} > sums %j to %i",
        f"failed: {EACH_FILE} > tagged $want",
        f"failed: {EACH_FILE} > group %i > fails",
    ]


def test_a_failing_node_subtest_is_shown_by_its_own_title(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    pattern = NODE_PATTERN.removeprefix("^")
    found, log = run_held(
        node_box, tmp_path, ("node", "--test", SUBTEST_FILE), SUBTEST_FILE, SUBTEST, pattern
    )
    before = held_out.try_matches(pattern, log.encode())
    assert before is not None
    assert sorted(before[0]) == [f"{CROSS} child fails", f"{CROSS} parent"]
    assert found.detail.splitlines() == [
        "held-out check held failed",
        "failed: parent",
        "failed: child fails",
    ]
