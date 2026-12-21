"""Playwright's JSON report, read through the shell that writes it, against its own output."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from check_support import definition

from relay_controller import evidence_playwright as report
from relay_controller.evidence import Finding, incomplete, runs
from relay_controller.expected_files import ExpectedTest
from relay_controller.expected_tests import expected_tests
from relay_controller.runners import Runner, invocation
from relay_domain.acceptance import CheckDefinition
from relay_domain.environments import NODE, NODE_BROWSER

SAMPLE = Path(__file__).parent / "support" / "playwright_report.json"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def second_run(tmp_path: Path, body: str) -> str:
    """The output of the second run, its Playwright replaced by `body`, under a nonce."""
    program = tmp_path / "playwright"
    program.write_text(f"#!/bin/sh\n{body}\n")
    program.chmod(0o755)
    done = subprocess.run(
        report.with_report([str(program), "test"], "n0nce"),
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def writes(path: Path) -> str:
    return f'cat "{path}" > "$PLAYWRIGHT_JSON_OUTPUT_FILE"'


def test_a_complete_report_passes_and_names_each_test_by_its_describe_titles(
    tmp_path: Path,
) -> None:
    text = second_run(tmp_path, writes(SAMPLE))
    expected = (
        ExpectedTest("tt/a.spec.js", "two"),
        ExpectedTest("tt/a.spec.js", "group > one"),
    )
    assert report.incomplete(text, "n0nce", expected) is None


def test_a_run_that_writes_no_report_is_incomplete(tmp_path: Path) -> None:
    text = second_run(tmp_path, "exit 0")
    assert "without writing a JSON report" in str(report.incomplete(text, "n0nce"))


def test_a_report_cut_short_is_incomplete(tmp_path: Path) -> None:
    half = tmp_path / "half.json"
    half.write_text(SAMPLE.read_text()[:4000])
    text = second_run(tmp_path, writes(half))
    assert "without writing a JSON report" in str(report.incomplete(text, "n0nce"))


def test_a_report_whose_counts_do_not_add_up_to_its_tests_is_incomplete(tmp_path: Path) -> None:
    data = json.loads(SAMPLE.read_text())
    data["stats"]["expected"] += 1
    changed = tmp_path / "counts.json"
    changed.write_text(json.dumps(data))
    text = second_run(tmp_path, writes(changed))
    assert "accounts for its tests" in str(report.incomplete(text, "n0nce"))


def test_a_report_printed_behind_another_nonce_is_not_read(tmp_path: Path) -> None:
    text = second_run(tmp_path, writes(SAMPLE))
    assert report.incomplete(text, "someone-else") is not None


def test_a_listed_test_the_report_does_not_show_is_named(tmp_path: Path) -> None:
    text = second_run(tmp_path, writes(SAMPLE))
    note = report.incomplete(text, "n0nce", (ExpectedTest("tt/a.spec.js", "never ran"),))
    assert (
        note
        == "playwright's report has no result for 1 of 1 listed test: never ran in tt/a.spec.js"
    )


def test_a_skipped_test_is_not_one_that_ran(tmp_path: Path) -> None:
    text = second_run(tmp_path, writes(SAMPLE))
    note = report.incomplete(text, "n0nce", (ExpectedTest("tt/a.spec.js", "three"),))
    assert note is not None
    assert "three" in note


def test_a_report_with_a_failed_test_is_incomplete_even_when_the_run_passed(tmp_path: Path) -> None:
    data = json.loads(SAMPLE.read_text())
    data["stats"]["unexpected"] = 1
    data["stats"]["expected"] -= 1
    data["suites"][0]["specs"][0]["tests"][0]["status"] = "unexpected"
    changed = tmp_path / "failed.json"
    changed.write_text(json.dumps(data))
    text = second_run(tmp_path, writes(changed))
    assert "failed test or an error" in str(report.incomplete(text, "n0nce"))


def test_options_that_change_the_reporter_or_only_print_leave_the_report_unjudged() -> None:
    assert report.known(["tests/a.spec.js", "--workers=2"])
    for option in ("--reporter=line", "--list", "--ui", "--help", "--"):
        assert not report.known(["tests/a.spec.js", option])


def check(*argv: str) -> CheckDefinition:
    return definition(*argv, environment=NODE_BROWSER, protected_paths=("tests/**",))


def test_the_runner_is_read_from_playwright_test_directly_or_through_npx() -> None:
    for argv in (
        ("playwright", "test", "a.spec.js"),
        ("npx", "playwright", "test", "a.spec.js"),
        ("npx", "--no-install", "playwright", "test", "a.spec.js"),
    ):
        found = invocation(check(*argv))
        assert (found.runner, found.args) == (Runner.PLAYWRIGHT, ("a.spec.js",)), argv
    assert invocation(check("npx", "playwright", "install")).runner is Runner.UNKNOWN
    assert invocation(check("npx", "playwright", "--version")).runner is Runner.UNKNOWN


def test_a_playwright_check_is_run_twice_unless_an_option_changes_the_report() -> None:
    assert runs(check("npx", "playwright", "test", "a.spec.js")) == 2
    assert runs(check("npx", "playwright", "test", "--list")) == 1


SPEC = """import { expect, test } from "@playwright/test";

test("opens the page", async ({ page }) => {});

test.describe("the cart", () => {
  test("starts empty", async ({ page }) => {});
  test.skip("is skipped", async ({ page }) => {});
});
"""


def test_the_tests_a_named_spec_declares_are_listed_with_their_describe_titles(
    tmp_path: Path,
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "cart.spec.js").write_text(SPEC)
    found = expected_tests(check("npx", "playwright", "test", "tests/cart.spec.js"), tmp_path)
    assert found == (
        ExpectedTest("tests/cart.spec.js", "opens the page"),
        ExpectedTest("tests/cart.spec.js", "the cart > starts empty"),
    )


def test_a_command_that_names_no_file_or_selects_tests_lists_nothing(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "cart.spec.js").write_text(SPEC)
    for argv in (
        ("npx", "playwright", "test"),
        ("npx", "playwright", "test", "cart"),
        ("npx", "playwright", "test", "tests/cart.spec.js", "--grep", "cart"),
        ("npx", "playwright", "test", "tests/cart.spec.js", "-c", "other.config.js"),
    ):
        assert expected_tests(check(*argv), tmp_path) is None, argv


def test_a_passed_check_whose_second_run_has_no_report_fails_where_no_honest_run_lacks_one(
    tmp_path: Path,
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "cart.spec.js").write_text(SPEC)
    log = tmp_path / "log"
    log.write_text("2 passed\n")
    found = incomplete(
        check("npx", "playwright", "test", "tests/cart.spec.js"),
        tmp_path,
        log,
        lambda repeat: b"\n",
    )
    assert isinstance(found, Finding)
    assert found.fatal
    assert "without writing a JSON report" in found


def test_a_playwright_command_in_plain_node_is_not_a_playwright_run() -> None:
    plain = definition("npx", "playwright", "test", "a.spec.js", environment=NODE)
    assert invocation(plain).runner is Runner.UNKNOWN
    assert runs(plain) == 1


def test_a_listed_test_is_not_masked_by_a_same_titled_test_in_another_spec(
    tmp_path: Path,
) -> None:
    def suite(file: str, status: str) -> dict[str, object]:
        return {
            "title": file,
            "file": file,
            "specs": [{"title": "same", "file": file, "tests": [{"status": status}]}],
        }

    data = {
        "stats": {"expected": 1, "skipped": 1, "unexpected": 0, "flaky": 0},
        "errors": [],
        "suites": [suite("a.spec.js", "skipped"), suite("b.spec.js", "expected")],
    }
    changed = tmp_path / "same.json"
    changed.write_text(json.dumps(data))
    text = second_run(tmp_path, writes(changed))
    note = report.incomplete(text, "n0nce", (ExpectedTest("tests/a.spec.js", "same"),))
    assert note == (
        "playwright's report has no result for 1 of 1 listed test: same in tests/a.spec.js"
    )
    assert report.incomplete(text, "n0nce", (ExpectedTest("tests/b.spec.js", "same"),)) is None


def shared_basename_report(tmp_path: Path, root: str | None) -> str:
    def suite(file: str, status: str) -> dict[str, object]:
        return {
            "title": file,
            "file": file,
            "specs": [{"title": "same", "file": file, "tests": [{"status": status}]}],
        }

    data: dict[str, object] = {
        "stats": {"expected": 1, "skipped": 1, "unexpected": 0, "flaky": 0},
        "errors": [],
        "suites": [suite("a/x.spec.js", "expected"), suite("b/x.spec.js", "skipped")],
    }
    if root is not None:
        data["config"] = {"rootDir": root}
    changed = tmp_path / "shared.json"
    changed.write_text(json.dumps(data))
    return second_run(tmp_path, writes(changed))


@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize("root", ["/work/tests", None])
def test_two_listed_tests_with_one_title_in_files_with_one_basename_are_told_apart(
    tmp_path: Path, root: str | None, backwards: bool
) -> None:
    text = shared_basename_report(tmp_path, root)
    listed = [ExpectedTest("tests/a/x.spec.js", "same"), ExpectedTest("tests/b/x.spec.js", "same")]
    note = report.incomplete(text, "n0nce", listed[::-1] if backwards else listed)
    assert note == (
        "playwright's report has no result for 1 of 2 listed tests: same in tests/b/x.spec.js"
    )


def test_a_test_directory_that_is_not_the_one_listed_is_not_matched_by_its_end(
    tmp_path: Path,
) -> None:
    text = shared_basename_report(tmp_path, "/work/other")
    note = report.incomplete(text, "n0nce", (ExpectedTest("tests/a/x.spec.js", "same"),))
    assert note is not None
    assert "tests/a/x.spec.js" in note
