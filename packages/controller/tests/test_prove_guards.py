import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from lean_support import PROOF_FILE, TRUSTED
from prove_support import command, prepared, replace

from relay_controller.main import main
from relay_domain.bundle import INDEX_FILE
from repo_fixture import Repo

PROTECTED = ["tests/**"]


def edits(*changes: tuple[str, dict[str, Any]]) -> Callable[[dict[str, Any]], None]:
    def apply(checks: dict[str, Any]) -> None:
        for check_id, fields in changes:
            replace(checks, check_id, **fields)

    return apply


def prove(
    directory: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any], dict[str, dict[str, Any]]]:
    code = main(["prove", str(directory), "--runner", "local", "--json"])
    document = json.loads(capsys.readouterr().out)
    found = {c["id"]: c for task in document["tasks"] for c in task["checks"]}
    return code, document, found


def test_a_passing_guard_beside_a_failing_check_is_accepted(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(c, "api-no-overlay", regression_guard=True),
    )
    code, _, found = prove(directory, capsys)
    assert code == 0
    assert found["api-no-overlay"]["classification"] == "passes"
    assert found["api-no-overlay"]["strength"] == "guard"
    assert found["api-no-overlay"]["guard"] is True


def test_a_guard_that_fails_guards_nothing(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(c, "api-no-overlay", argv=["false"], regression_guard=True),
    )
    code, document, found = prove(directory, capsys)
    assert code == 1
    assert found["api-no-overlay"]["classification"] == "fails"
    assert found["api-no-overlay"]["strength"] == "unproven"
    assert "regression_guard" in found["api-no-overlay"]["advice"]
    assert document["proven"] is False


def test_a_guard_that_cannot_run_is_a_problem(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(
            c, "api-no-overlay", argv=["relay-no-such-program"], regression_guard=True
        ),
    )
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert found["api-no-overlay"]["classification"] == "wrong_reason"


def test_a_guard_beside_a_check_that_does_not_fail_properly_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=edits(
            ("api-no-overlay", {"regression_guard": True}),
            ("api-has-reach", {"argv": ["relay-no-such-program"]}),
            ("api-held-out", {"argv": ["true"], "feedback_pattern": None}),
        ),
    )
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert found["api-no-overlay"]["classification"] == "passes"
    assert found["api-no-overlay"]["strength"] == "unproven"
    assert found["api-no-overlay"]["advice"] == "fix another check of the task so it fails now"


def test_a_plain_check_that_passes_says_how_to_proceed(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=lambda c: replace(c, "api-has-reach", argv=["true"]))
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert "regression guard" in found["api-has-reach"]["advice"]
    assert main(["prove", str(directory), "--runner", "local"]) == 1
    assert "next: mark it a regression guard" in capsys.readouterr().out


def test_a_task_of_unprotected_checks_is_weak_marked_and_still_proven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    code, document, found = prove(directory, capsys)
    assert code == 0
    assert {c["strength"] for c in found.values()} == {"weak"}
    assert {task["strength"] for task in document["tasks"]} == {"weak"}
    assert main(["prove", str(directory), "--runner", "local"]) == 0
    table = capsys.readouterr().out
    assert "! task api is weak" in table
    for word in ("strong:", "adequate:", "weak:", "guard:", "unproven:"):
        assert word in table


def test_an_unusual_exit_status_makes_a_protected_check_weak(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=lambda c: replace(c, "guide-covers-both", protected_paths=PROTECTED),
    )
    code, _, found = prove(directory, capsys)
    assert code == 0
    assert found["guide-covers-both"]["caution"] is not None
    assert found["guide-covers-both"]["strength"] == "weak"


def test_a_lean_check_is_unproven_with_its_structure(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo, "lean-proof", files={PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
    )
    code, document, found = prove(directory, capsys)
    assert code == 0
    assert {c["strength"] for c in found.values()} == {"unproven"}
    assert {c["structure"] for c in found.values()} == {"ok"}
    assert document["tasks"][0]["strength"] == "unproven"


def test_the_document_names_the_handoff_it_describes(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    _, document, _ = prove(directory, capsys)
    index = json.loads((directory / INDEX_FILE).read_text())
    acceptance = hashlib.sha256((directory / "acceptance.json").read_bytes()).hexdigest()
    assert document["commit"] == repo.git("rev-parse", "HEAD")
    assert document["acceptance_sha256"] == acceptance
    assert document["manifest_sha256"] == index["manifest_sha256"]


PYTEST = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
FAILING_TEST = "def test_x():\n    assert False\n"
WRITES_TESTS = ('writable_paths: ["src/**"]', 'writable_paths: ["src/**", "tests/**"]')


def swapped(*pairs: tuple[str, str]) -> Callable[[Path], None]:
    def touch(directory: Path) -> None:
        path = directory / "run.yaml"
        text = path.read_text()
        for old, new in pairs:
            assert old in text
            text = text.replace(old, new, 1)
        path.write_text(text)

    return touch


def add_check(*argv: str, **fields: Any) -> Callable[[dict[str, Any]], None]:
    def edit(checks: dict[str, Any]) -> None:
        checks["checks"].append(command(argv[0], *argv[1:], **fields))

    return edit


def test_pytest_on_a_file_the_worker_may_write_is_weak(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=edits(("api-has-reach", {"argv": [*PYTEST, "tests/x.py"]})),
        files={"tests/x.py": FAILING_TEST},
        touch=swapped(WRITES_TESTS),
    )
    code, document, found = prove(directory, capsys)
    assert code == 0
    assert found["api-has-reach"]["strength"] == "weak"
    assert "tests/x.py" in document["tasks"][0]["strength_reason"]


def test_pytest_on_a_protected_file_is_adequate(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=edits(
            ("api-has-reach", {"argv": [*PYTEST, "tests/x.py"], "protected_paths": PROTECTED})
        ),
        files={"tests/x.py": FAILING_TEST},
    )
    code, document, found = prove(directory, capsys)
    assert code == 0
    assert found["api-has-reach"]["strength"] == "adequate"
    assert document["tasks"][0]["strength"] == "adequate"


def test_protected_paths_that_cover_something_else_leave_the_check_weak(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        acceptance=edits(
            ("api-has-reach", {"argv": [*PYTEST, "tests/x.py"], "protected_paths": ["docs/**"]})
        ),
        files={"tests/x.py": FAILING_TEST},
        touch=swapped(WRITES_TESTS),
    )
    _, _, found = prove(directory, capsys)
    assert found["api-has-reach"]["strength"] == "weak"


@pytest.mark.parametrize(("protected", "strength"), [([], "weak"), (["scripts/**"], "strong")])
def test_a_held_out_check_is_strong_only_when_nothing_it_runs_is_exposed(
    repo: Repo, capsys: pytest.CaptureFixture[str], protected: list[str], strength: str
) -> None:
    held = {"argv": ["sh", "scripts/run.sh", "checks/hidden.sh"], "protected_paths": protected}
    directory = prepared(
        repo,
        "held-out",
        acceptance=edits(("api-held-out", held), ("api-no-overlay", {"regression_guard": True})),
        files={"scripts/run.sh": 'sh "$1"\n'},
        touch=swapped(('writable_paths: ["src/**"]', 'writable_paths: ["src/**", "scripts/**"]')),
    )
    code, _, found = prove(directory, capsys)
    assert code == 0
    assert found["api-held-out"]["classification"] == "fails"
    assert found["api-held-out"]["strength"] == strength


def test_a_guard_beside_a_wrong_reason_check_of_its_own_task_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def edit(checks: dict[str, Any]) -> None:
        replace(checks, "cli-present", argv=["true"], regression_guard=True)
        add_check("cli-broken", "relay-no-such-program")(checks)

    directory = prepared(
        repo,
        acceptance=edit,
        touch=swapped(
            ("acceptance_checks: [cli-present]", "acceptance_checks: [cli-present, cli-broken]")
        ),
    )
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert found["api-has-reach"]["classification"] == "fails"
    assert found["cli-broken"]["classification"] == "wrong_reason"
    assert found["cli-present"]["classification"] == "passes"
    assert found["cli-present"]["strength"] == "unproven"


def test_a_guard_beside_only_a_lean_check_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        "lean-proof",
        acceptance=add_check("keeps", "true", regression_guard=True),
        files={PROOF_FILE: TRUSTED.read_text(encoding="utf-8")},
        touch=swapped(
            ("acceptance_checks: [proof-builds", "acceptance_checks: [keeps, proof-builds")
        ),
    )
    code, _, found = prove(directory, capsys)
    assert code == 1
    assert found["keeps"]["classification"] == "passes"
    assert found["keeps"]["strength"] == "unproven"


def test_a_check_shared_by_two_tasks_is_judged_in_each(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(
        repo,
        touch=swapped(
            ("acceptance_checks: [cli-present]", "acceptance_checks: [cli-present, api-has-reach]")
        ),
    )
    code, document, _ = prove(directory, capsys)
    assert code == 0
    listed = {task["id"]: [c["id"] for c in task["checks"]] for task in document["tasks"]}
    assert listed["api"] == ["api-has-reach"]
    assert listed["cli"] == ["cli-present", "api-has-reach"]


def test_a_held_out_guard_beside_a_failing_check_is_accepted(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    held = {"argv": ["true"], "feedback_pattern": None, "regression_guard": True}
    directory = prepared(
        repo,
        "held-out",
        acceptance=edits(("api-held-out", held), ("api-no-overlay", {"regression_guard": True})),
    )
    code, _, found = prove(directory, capsys)
    assert code == 0
    assert (found["api-held-out"]["strength"], found["api-held-out"]["reason"]) == (
        "guard",
        "exit status 0",
    )


def test_the_weak_line_says_what_was_found_and_nothing_more(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo)
    assert main(["prove", str(directory), "--runner", "local"]) == 0
    table = capsys.readouterr().out
    assert "! task api is weak: api-has-reach: it runs or reads src/api.txt" in table
    assert "satisfy it without doing the work" not in table
