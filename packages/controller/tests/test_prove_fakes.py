"""Trivial wrong implementations laid over a task's writable files, through the real prove."""

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from prove_support import command, prepared, replace

from relay_controller.check_result import Executed
from relay_controller.main import main
from relay_controller.prove_classify import Kind
from relay_controller.prove_fakes import (
    EMPTY,
    FAKES,
    IDENTITY,
    _verdicts,
    overlay,
    rewritten,
    targets,
)
from relay_controller.prove_recording import Recording
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.manifest import Task
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

PYTEST = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
STUB = "def reach(graph, start):\n    raise NotImplementedError\n"
LOOSE = "from src.reach import reach\n\n\ndef test_reach():\n    assert reach({'a': ['b']}, 'a')\n"
EXACT = (
    "from src.reach import reach\n\n\ndef test_reach():\n"
    "    assert reach({'a': ['b'], 'b': []}, 'a') == {'a', 'b'}\n"
)
ZERO = (
    "from src.reach import reach\n\n\ndef test_reach():\n    assert reach({'a': ['b']}, 'a') == 0\n"
)
FILES = {
    "src/reach.py": STUB,
    "tests/test_loose.py": LOOSE,
    "tests/test_exact.py": EXACT,
    "tests/test_zero.py": ZERO,
}


def adding(*names: str, writable: str | None = None) -> Callable[[Path], None]:
    def touch(directory: Path) -> None:
        path = directory / "run.yaml"
        text = path.read_text().replace(
            "acceptance_checks: [api-has-reach]",
            f"acceptance_checks: [api-has-reach, {', '.join(names)}]",
        )
        if writable is not None:
            text = text.replace('writable_paths: ["src/**"]', f"writable_paths: {writable}")
        path.write_text(text)

    return touch


two_checks = adding("api-exact")


def writing(paths: str) -> Callable[[Path], None]:
    def touch(directory: Path) -> None:
        path = directory / "run.yaml"
        path.write_text(path.read_text().replace('["src/**"]', paths))

    return touch


def with_loose(checks: dict[str, Any]) -> None:
    replace(checks, "api-has-reach", argv=[*PYTEST, "tests/test_loose.py"])


def with_both(checks: dict[str, Any]) -> None:
    with_loose(checks)
    checks["checks"].append(command("api-exact", *PYTEST, "tests/test_exact.py"))


def prove(directory: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> tuple[int, Any, str]:
    code = main(["prove", str(directory), "--runner", "local", "--json", *flags])
    out = capsys.readouterr()
    return code, json.loads(out.out), out.err


def found(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for task in document["tasks"] for c in task["checks"]}


def test_a_check_that_passes_on_return_true_is_weak_and_names_the_fake(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=with_both, files=FILES, touch=two_checks)
    code, document, _ = prove(directory, capsys, "--fakes")
    checks = found(document)
    loose = checks["api-has-reach"]
    assert document["schema_version"] == "3.2"
    assert loose["strength"] == "weak"
    api = next(task for task in document["tasks"] if task["id"] == "api")
    assert api["strength"] == "weak"
    assert api["strength_reason"].startswith("api-has-reach: it passes with every function")
    assert loose["rejects"]["total"] == len(FAKES)
    assert "every function returns True" in loose["rejects"]["accepted"]
    assert IDENTITY in loose["rejects"]["accepted"]
    rejects = loose["rejects"]
    assert rejects["rejected"] + rejects["errored"] + len(rejects["accepted"]) == len(FAKES)
    assert loose["ok"] is True
    assert code == 0


def test_a_check_that_rejects_every_fake_it_can_shows_the_errors_apart(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=with_both, files=FILES, touch=two_checks)
    _, document, _ = prove(directory, capsys, "--fakes")
    exact = found(document)["api-exact"]
    assert exact["rejects"] == {
        "rejected": 8,
        "errored": 1,
        "not_run": 0,
        "total": 9,
        "accepted": [],
    }
    assert exact["advice"] is None


def test_a_sole_check_that_accepts_a_fake_leaves_the_task_unproven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=with_loose, files=FILES)
    code, document, _ = prove(directory, capsys, "--fakes")
    api = next(task for task in document["tasks"] if task["id"] == "api")
    check = found(document)["api-has-reach"]
    assert code == 1
    assert document["proven"] is False
    assert api["strength"] == "unproven"
    assert "every function returns True" in api["strength_reason"]
    assert (check["classification"], check["ok"], check["strength"]) == ("fails", False, "unproven")


def test_without_the_flag_no_fake_is_tried(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    directory = prepared(repo, acceptance=with_loose, files=FILES)
    code, document, _ = prove(directory, capsys)
    assert code == 0
    assert document["schema_version"] == "3.0"
    assert "rejects" not in found(document)["api-has-reach"]


def test_a_task_without_python_files_reports_its_fakes_skipped(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def reads_a_text_file(checks: dict[str, Any]) -> None:
        replace(checks, "api-has-reach", argv=["sh", "-c", "grep -q reach src/api.txt"])

    directory = prepared(repo, acceptance=reads_a_text_file)
    code, document, notes = prove(directory, capsys, "--fakes")
    assert code == 0
    assert document["schema_version"] == "3.2"
    assert all("rejects" not in check for check in found(document).values())
    assert "api: fakes skipped: only Python files can be rewritten safely" in notes
    assert ".txt" in notes


def test_the_table_shows_the_count_beside_each_check(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=with_both, files=FILES, touch=two_checks)
    assert main(["prove", str(directory), "--runner", "local", "--fakes"]) == 0
    table = capsys.readouterr().out
    assert "rejects 8/9, 1 errored" in table
    assert "every function returns True laid over the code" in table


SOURCE = '''
import os

LIMIT = 3


def plain(a, b):
    """Doc."""
    return a + b


async def waiting(value):
    return value


def counting():
    yield 1
    yield 2


def outer(value):
    def inner():
        return value

    return inner()


class Box:
    def __init__(self, item):
        self.item = item

    @property
    def doubled(self):
        return self.item * 2

    def method(self, item):
        return item

    def __repr__(self):
        return "Box"

    @staticmethod
    def build(first):
        return first
'''
CONSTANT_FAKES: dict[str, Any] = {
    "every function returns None": None,
    "every function returns 0": 0,
    "every function returns an empty string": "",
    "every function returns an empty list": [],
    "every function returns True": True,
    "every function returns False": False,
}


def load(fake: str) -> dict[str, Any]:
    scope: dict[str, Any] = {}
    exec(compile(rewritten(SOURCE, fake), "fake", "exec"), scope)
    return scope


def test_each_constant_fake_returns_its_constant() -> None:
    assert rewritten(SOURCE, EMPTY) == ""
    for fake, value in CONSTANT_FAKES.items():
        scope = load(fake)
        assert scope["plain"](1, 2) == value
        assert type(scope["plain"](1, 2)) is type(value)
        assert scope["Box"].build("x") == value
        assert scope["Box"](3).method("x") == value
    with pytest.raises(NotImplementedError):
        load("every function raises NotImplementedError")["plain"](1, 2)


def test_a_class_with_an_init_is_constructed_under_every_fake_that_returns() -> None:
    for fake in (*CONSTANT_FAKES, IDENTITY):
        box = load(fake)["Box"](3)
        assert type(box).__name__ == "Box"
    with pytest.raises(NotImplementedError):
        load("every function raises NotImplementedError")["Box"](3)


def test_a_property_and_a_nested_function_are_rewritten() -> None:
    for fake, value in CONSTANT_FAKES.items():
        scope = load(fake)
        assert scope["Box"](3).doubled == value
        assert scope["outer"](5) == value
    assert load(IDENTITY)["outer"](5) == 5


def test_an_async_function_runs_under_the_fakes() -> None:
    assert asyncio.run(load(IDENTITY)["waiting"](5)) == 5
    assert asyncio.run(load("every function returns True")["waiting"](5)) is True


def test_the_identity_fake_returns_the_first_argument_but_not_self() -> None:
    scope = load(IDENTITY)
    assert scope["plain"](7, 8) == 7
    assert scope["Box"](3).method("item") == "item"
    assert scope["Box"].build("first") == "first"


def test_dunder_methods_other_than_init_are_left_alone() -> None:
    for fake in (*CONSTANT_FAKES, IDENTITY):
        assert repr(load(fake)["Box"](3)) == "Box"


def test_generators_and_module_level_code_survive() -> None:
    for fake in (*CONSTANT_FAKES, IDENTITY, "every function raises NotImplementedError"):
        scope = load(fake)
        assert list(scope["counting"]()) == [1, 2]
        assert scope["LIMIT"] == 3


def test_source_that_is_not_python_is_refused() -> None:
    with pytest.raises(SyntaxError):
        rewritten("def (:\n", "every function returns None")


def task(*writable: str) -> Task:
    return Task.model_validate(
        {
            "id": "api",
            "kind": "code",
            "environment": "shell@project",
            "goal": "Add reach.",
            "writable_paths": list(writable),
            "model_budget_usd": "1.00",
            "route_policy": "standard-code@1",
            "acceptance_checks": ["unit"],
        }
    )


def definition(**fields: Any) -> CheckDefinition:
    return CheckDefinition.model_validate(command("unit", "sh", "-c", "exit 1", **fields))


def test_protected_held_out_reserved_and_test_files_are_not_rewritten(tmp_path: Path) -> None:
    tracked = [
        "src/lib/util.py",
        "src/reach.py",
        "src/kept.py",
        "src/held.py",
        "src/test_reach.py",
        "src/reach_test.py",
        "src/conftest.py",
        "src/named.py",
        "src/tests/helpers.py",
        "src/testing/helpers.py",
        "src/test/helpers.py",
        ".github/tool.py",
        "CHANGELOG.md",
    ]
    check = definition(protected_paths=["src/kept.py"], argv=["python", "src/named.py", "src/lib"])
    held = {"unit": {"src/held.py": tmp_path / "x"}}
    assert targets(task("src/**", ".github/**"), [check], [check], tracked, held) == [
        "src/reach.py"
    ]


def test_overlay_writes_one_fake_over_a_tree_and_leaves_the_source_alone(tmp_path: Path) -> None:
    files = {"src/reach.py": STUB}
    first, second = tmp_path / "one", tmp_path / "two"
    for tree in (first, second):
        (tree / "src").mkdir(parents=True)
        (tree / "src" / "reach.py").write_text(STUB)
        (tree / "src" / "other.py").write_text("UNTOUCHED = 1\n")
    overlay(files, "every function returns True")(first)
    overlay(files, IDENTITY)(second)
    assert "return True" in (first / "src/reach.py").read_text()
    assert "return graph" in (second / "src/reach.py").read_text()
    assert (first / "src/other.py").read_text() == "UNTOUCHED = 1\n"
    assert files == {"src/reach.py": STUB}


def test_each_fake_is_laid_over_a_fresh_tree_of_the_pinned_commit(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def looks_for_none(checks: dict[str, Any]) -> None:
        replace(checks, "api-has-reach", argv=["sh", "-c", "grep -q 'return None' src/reach.py"])

    directory = prepared(repo, acceptance=looks_for_none, files=FILES)
    _, document, _ = prove(directory, capsys, "--fakes")
    rejects = found(document)["api-has-reach"]["rejects"]
    assert rejects["accepted"] == ["every function returns None"]
    assert rejects["rejected"] == len(FAKES) - 1
    assert repo.git("show", "HEAD:src/reach.py") + "\n" == STUB


def test_a_test_file_the_task_may_write_is_not_rewritten(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def unprotected(checks: dict[str, Any]) -> None:
        with_both(checks)
        replace(checks, "api-exact", protected_paths=["docs/**"])
        replace(checks, "api-has-reach", protected_paths=["docs/**"])

    directory = prepared(
        repo,
        acceptance=unprotected,
        files=FILES,
        touch=adding("api-exact", writable='["src/**", "tests/**"]'),
    )
    _, document, _ = prove(directory, capsys, "--fakes")
    assert found(document)["api-exact"]["rejects"]["accepted"] == []


def test_two_checks_that_accept_the_same_fake_leave_the_task_unproven(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def both_loose(checks: dict[str, Any]) -> None:
        with_loose(checks)
        checks["checks"].append(command("api-loose-too", *PYTEST, "tests/test_loose.py"))

    directory = prepared(repo, acceptance=both_loose, files=FILES, touch=adding("api-loose-too"))
    code, document, _ = prove(directory, capsys, "--fakes")
    api = next(task for task in document["tasks"] if task["id"] == "api")
    checks = found(document)
    assert code == 1
    assert api["strength"] == "unproven"
    assert "laid over the code passes every check of the task" in api["strength_reason"]
    assert [checks[name]["ok"] for name in ("api-has-reach", "api-loose-too")] == [False, False]


def test_two_checks_that_accept_different_fakes_are_each_weak(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def different(checks: dict[str, Any]) -> None:
        with_loose(checks)
        checks["checks"].append(command("api-zero", *PYTEST, "tests/test_zero.py"))

    directory = prepared(repo, acceptance=different, files=FILES, touch=adding("api-zero"))
    code, document, _ = prove(directory, capsys, "--fakes")
    api = next(task for task in document["tasks"] if task["id"] == "api")
    checks = found(document)
    assert code == 0
    assert api["strength"] == "weak"
    assert {checks[name]["strength"] for name in ("api-has-reach", "api-zero")} == {"weak"}


def test_a_task_mixing_python_and_another_language_is_skipped(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def fails_plainly(checks: dict[str, Any]) -> None:
        replace(checks, "api-has-reach", argv=["sh", "-c", "exit 1"])

    directory = prepared(
        repo,
        acceptance=fails_plainly,
        files={"src/reach.py": STUB, "src/reach.go": "package reach\n"},
    )
    code, document, notes = prove(directory, capsys, "--fakes")
    assert code == 0
    assert "rejects" not in found(document)["api-has-reach"]
    assert "api: fakes skipped: only Python files can be rewritten safely" in notes
    assert ".go" in notes


def test_a_file_that_is_not_python_skips_the_task(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def fails_plainly(checks: dict[str, Any]) -> None:
        replace(checks, "api-has-reach", argv=["sh", "-c", "exit 1"])

    directory = prepared(repo, acceptance=fails_plainly, files={"src/reach.py": "def (:\n"})
    code, document, notes = prove(directory, capsys, "--fakes")
    assert code == 0
    assert "rejects" not in found(document)["api-has-reach"]
    assert "src/reach.py cannot be read as Python" in notes


def test_a_helper_module_under_a_tests_directory_is_not_rewritten(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    helper = "def assert_valid(value):\n    assert value == {'a', 'b'}\n"
    user = (
        "from src.reach import reach\nfrom tests.helpers import assert_valid\n\n\n"
        "def test_reach():\n    assert_valid(reach({'a': ['b'], 'b': []}, 'a'))\n"
    )

    def over_a_directory(checks: dict[str, Any]) -> None:
        replace(checks, "api-has-reach", argv=[*PYTEST, "tests/"], protected_paths=["docs/**"])

    directory = prepared(
        repo,
        acceptance=over_a_directory,
        files={"src/reach.py": STUB, "tests/helpers.py": helper, "tests/test_user.py": user},
        touch=writing('["src/**", "tests/**"]'),
    )
    code, document, _ = prove(directory, capsys, "--fakes")
    check = found(document)["api-has-reach"]
    assert code == 0
    assert check["rejects"]["accepted"] == []
    assert check["rejects"]["rejected"] == 8


def test_a_task_that_may_write_only_tests_says_so_on_the_task(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def plain(checks: dict[str, Any]) -> None:
        replace(checks, "api-has-reach", argv=["sh", "-c", "exit 1"], protected_paths=["docs/**"])

    directory = prepared(
        repo,
        acceptance=plain,
        files={"tests/test_reach.py": LOOSE},
        touch=writing('["tests/**"]'),
    )
    code, document, notes = prove(directory, capsys, "--fakes")
    api = next(task for task in document["tasks"] if task["id"] == "api")
    assert code == 0
    assert document["schema_version"] == "3.2"
    assert "other than tests" in api["fakes"]
    assert f"api: {api['fakes']}" in notes
    assert "rejects" not in found(document)["api-has-reach"]


def record(check: str, outcome: CheckOutcome, status: int | None) -> CheckRecord:
    return CheckRecord(
        check_id=check,
        version=1,
        adapter="command",
        outcome=outcome,
        commit="1" * 40,
        argv=("sh",),
        exit_status=status,
        detail="",
        held_out=False,
    )


def test_a_run_that_was_not_completed_or_concluded_is_not_counted(tmp_path: Path) -> None:
    items = [
        CheckDefinition.model_validate(command(name, "sh", "-c", "exit 1"))
        for name in ("env", "open", "failed")
    ]
    records = [
        record("env", CheckOutcome.ENVIRONMENT_ERROR, None),
        record("open", CheckOutcome.INCONCLUSIVE, None),
        record("failed", CheckOutcome.FAILED, 1),
    ]
    seen = Recording(None)  # type: ignore[arg-type]
    seen.seen["failed"] = (Executed(CheckOutcome.FAILED, 1, "exited with status 1"), 0.1)
    assert {
        name: found.kind for name, found in _verdicts(items, records, tmp_path, seen).items()
    } == {"failed": Kind.FAILS}
