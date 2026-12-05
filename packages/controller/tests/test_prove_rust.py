"""What prove makes of Rust checks, with the output the real toolchain wrote and no Docker."""

import shutil
from pathlib import Path

import pytest
from rust_handoff import ASSERTION_STUB, PATTERN, rust_handoff, rust_repo
from rust_support import RUST

from relay_controller.check_result import Executed
from relay_controller.prove import prove
from relay_controller.prove_classify import Kind, classify
from relay_controller.prove_exposure import exposure
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.proof import Strength
from relay_store.gitio import git
from repo_fixture import Repo

FAILED = Executed(CheckOutcome.FAILED, 101, "exited with status 101")
ASSERTION = b"""running 3 tests
test total_counts_negatives ... FAILED
test shout_of_nothing_is_a_bang ... FAILED
test total_of_nothing_is_zero ... FAILED

failures:

---- total_counts_negatives stdout ----

thread 'total_counts_negatives' panicked at tests/holdout.rs:7:5:
assertion `left == right` failed
  left: 2
 right: -3

failures:
    shout_of_nothing_is_a_bang
    total_counts_negatives
    total_of_nothing_is_zero

test result: FAILED. 0 passed; 3 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

error: test failed, to rerun pass `--test holdout`
"""
NO_COMPILE = b"""error[E0425]: cannot find function `shout` in crate `toy`
 --> tests/holdout.rs:12:19
   |
12 |     assert_eq!(toy::shout(""), "!");
   |                     ^^^^^ not found in `toy`

For more information about this error, try `rustc --explain E0425`.
error: could not compile `toy` (test "holdout") due to 1 previous error
"""
LIB_WITHOUT_TESTS = b"""running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

running 2 tests
test renders_signed ... ok
test total_is_wrong ... FAILED

failures:

test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

error: test failed, to rerun pass `--test render`
"""
NOTHING_RAN = b"""running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
"""


def definition(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": RUST,
            "argv": argv,
            "timeout_seconds": 600,
        }
        | fields
    )


HELD = definition("cargo", "test", "--test", "holdout", held_out="held", feedback_pattern=PATTERN)
UNIT = definition("cargo", "test", id="unit")


@pytest.mark.parametrize(
    ("check", "output", "kind", "reason"),
    [
        (HELD, ASSERTION, Kind.FAILS, "exit status 101, 3 distinct pattern matches"),
        (HELD, NO_COMPILE, Kind.WRONG_REASON, "exit status 101, 0 distinct pattern matches"),
        (UNIT, ASSERTION, Kind.FAILS, "exited with status 101"),
        (UNIT, NO_COMPILE, Kind.FAILS, "exited with status 101"),
        (UNIT, LIB_WITHOUT_TESTS, Kind.FAILS, "exited with status 101"),
        (UNIT, NOTHING_RAN, Kind.WRONG_REASON, "the output shows no test ran"),
    ],
    ids=[
        "held-assertion",
        "held-no-compile",
        "unit-assertion",
        "unit-no-compile",
        "unit-lib-without-tests",
        "unit-nothing-ran",
    ],
)
def test_cargo_test_exits_101_for_both_failures_so_only_the_feedback_pattern_tells_them_apart(
    check: CheckDefinition, output: bytes, kind: Kind, reason: str
) -> None:
    verdict = classify(check, FAILED, "", output)
    assert (verdict.kind, verdict.status, verdict.reason) == (kind, 101, reason)
    assert verdict.caution is None


def test_a_check_that_runs_cargo_is_weak_because_prove_cannot_tell_what_cargo_reads(
    repo: Repo, tmp_path: Path
) -> None:
    _, handoff = rust_handoff(tmp_path, rust_repo(repo, ASSERTION_STUB))
    task = handoff.manifest.tasks[0]
    tracked = frozenset(
        git(repo.root, "ls-tree", "-r", "--name-only", "HEAD").stdout.decode().split()
    )
    for name in ("unit", "held"):
        found = exposure(
            task,
            handoff.acceptance.check(name),
            handoff.acceptance.checks,
            handoff.held_out,
            tracked,
        )
        assert found.exposed is None
        assert found.unknown == "cargo reads files its arguments do not name"
        assert not found.covered


def test_prove_on_a_machine_without_cargo_reports_that_the_program_could_not_start(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, handoff = rust_handoff(tmp_path, rust_repo(repo, ASSERTION_STUB))
    only_git = tmp_path / "bin"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git") or "git")
    monkeypatch.setenv("PATH", str(only_git))
    report = prove(handoff, tmp_path / "scratch")
    assert [(line.classification.value, line.strength, line.ok) for line in report.lines] == [
        ("wrong_reason", Strength.UNPROVEN, False)
    ] * 2
    unit, held = report.lines
    assert unit.reason.startswith("could not start cargo: it is not on the controller's PATH")
    assert held.reason == "no exit status"
    assert not report.proven
