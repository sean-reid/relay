"""What prove makes of Go checks, with the output the real toolchain wrote and no Docker."""

import shutil
from pathlib import Path

import pytest
from go_handoff import ASSERTION_STUB, PATTERN, go_handoff, go_repo
from go_support import GO

from relay_controller.check_result import Executed
from relay_controller.prove import prove
from relay_controller.prove_classify import Kind, classify
from relay_controller.prove_exposure import exposure
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.proof import Strength
from relay_store.gitio import git
from repo_fixture import Repo

FAILED = Executed(CheckOutcome.FAILED, 1, "exited with status 1")
ASSERTION = b"""--- FAIL: TestTotalEmpty (0.00s)
    api_test.go:11: Total(nil) = 1, want 0
--- FAIL: TestTotalNegative (0.00s)
    api_test.go:17: Total = 1, want -3
--- FAIL: TestShoutEmpty (0.00s)
    api_test.go:23: Shout = "", want "!"
FAIL
FAIL\texample.test/toy/holdout\t0.001s
FAIL
"""
NO_COMPILE = b"""FAIL\texample.test/toy/holdout [build failed]
FAIL
# example.test/toy/holdout_test [example.test/toy/holdout.test]
holdout/api_test.go:22:16: undefined: toy.Shout
"""
UNTESTED_PACKAGE = b"""--- FAIL: TestTotal (0.00s)
    toy_test.go:7: Total = 1
--- FAIL: TestShout (0.00s)
    toy_test.go:13: Shout = "hi"
FAIL
FAIL\texample.test/toy\t0.001s
--- FAIL: TestLines (0.00s)
    main_test.go:10: lines = ["a" "b"]
FAIL
FAIL\texample.test/toy/cmd/shout\t0.002s
?   \texample.test/toy/util\t[no test files]
FAIL
"""


def definition(*argv: str, **fields: object) -> CheckDefinition:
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


HELD = definition(
    "go", "test", "-count=1", "./holdout", held_out="heldout/held", feedback_pattern=PATTERN
)
UNIT = definition("go", "test", "-count=1", "./...", id="unit")


@pytest.mark.parametrize(
    ("check", "output", "kind", "reason"),
    [
        (HELD, ASSERTION, Kind.FAILS, "exit status 1, 3 distinct pattern matches"),
        (HELD, NO_COMPILE, Kind.WRONG_REASON, "exit status 1, 0 distinct pattern matches"),
        (UNIT, ASSERTION, Kind.FAILS, "exited with status 1"),
        (UNIT, NO_COMPILE, Kind.FAILS, "exited with status 1"),
        (UNIT, UNTESTED_PACKAGE, Kind.WRONG_REASON, "the output shows no test ran"),
    ],
    ids=["held-assertion", "held-no-compile", "unit-assertion", "unit-no-compile", "unit-untested"],
)
def test_go_test_exits_1_for_both_failures_so_only_the_feedback_pattern_tells_them_apart(
    check: CheckDefinition, output: bytes, kind: Kind, reason: str
) -> None:
    verdict = classify(check, FAILED, "", output)
    assert (verdict.kind, verdict.status, verdict.reason) == (kind, 1, reason)


def test_a_check_that_runs_go_is_weak_because_prove_cannot_tell_what_go_reads(
    repo: Repo, tmp_path: Path
) -> None:
    _, handoff = go_handoff(tmp_path, go_repo(repo, ASSERTION_STUB))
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
        assert found.unknown == "go reads files its arguments do not name"
        assert not found.covered


def test_prove_on_a_machine_without_go_reports_that_the_program_could_not_start(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, handoff = go_handoff(tmp_path, go_repo(repo, ASSERTION_STUB))
    only_git = tmp_path / "bin"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git") or "git")
    monkeypatch.setenv("PATH", str(only_git))
    report = prove(handoff, tmp_path / "scratch")
    assert [(line.classification.value, line.strength, line.ok) for line in report.lines] == [
        ("wrong_reason", Strength.UNPROVEN, False)
    ] * 2
    unit, held = report.lines
    assert unit.reason.startswith("could not start go: it is not on the controller's PATH")
    assert held.reason == "no exit status"
    assert not report.proven
