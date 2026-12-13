"""Trivial wrong implementations laid over a task's writable files, through the real prove."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from prove_support import command, prepared, replace

from relay_controller.main import main
from relay_controller.prove_fakes import EMPTY, FAKES, IDENTITY, rewritten
from repo_fixture import Repo

PYTEST = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
STUB = "def reach(graph, start):\n    raise NotImplementedError\n"
LOOSE = "from src.reach import reach\n\n\ndef test_reach():\n    assert reach({'a': ['b']}, 'a')\n"
EXACT = (
    "from src.reach import reach\n\n\ndef test_reach():\n"
    "    assert reach({'a': ['b'], 'b': []}, 'a') == {'a', 'b'}\n"
)
FILES = {"src/reach.py": STUB, "tests/test_loose.py": LOOSE, "tests/test_exact.py": EXACT}


def two_checks(directory: Path) -> None:
    path = directory / "run.yaml"
    path.write_text(
        path.read_text().replace(
            "acceptance_checks: [api-has-reach]", "acceptance_checks: [api-has-reach, api-exact]"
        )
    )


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
    assert loose["rejects"]["rejected"] == len(FAKES) - len(loose["rejects"]["accepted"])
    assert loose["ok"] is True
    assert code == 0


def test_a_check_that_rejects_every_fake_shows_all_of_them(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=with_both, files=FILES, touch=two_checks)
    _, document, _ = prove(directory, capsys, "--fakes")
    exact = found(document)["api-exact"]
    assert exact["rejects"] == {"rejected": len(FAKES), "total": len(FAKES), "accepted": []}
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
    directory = prepared(repo)
    code, document, notes = prove(directory, capsys, "--fakes")
    assert code == 0
    assert document["schema_version"] == "3.0"
    assert all("rejects" not in check for check in found(document).values())
    assert "api: fakes skipped: only Python files can be rewritten safely" in notes
    assert ".txt" in notes


def test_the_table_shows_the_count_beside_each_check(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, acceptance=with_both, files=FILES, touch=two_checks)
    assert main(["prove", str(directory), "--runner", "local", "--fakes"]) == 0
    table = capsys.readouterr().out
    assert f"rejects {len(FAKES)}/{len(FAKES)}" in table
    assert "every function returns True laid over the code" in table


SOURCE = '''
import os

LIMIT = 3


def plain(a, b):
    """Doc."""
    return a + b


async def waiting(value):
    return value


class Box:
    def method(self, item):
        return item

    @staticmethod
    def build(first):
        return first
'''


def run(fake: str, name: str, *args: Any) -> Any:
    scope: dict[str, Any] = {}
    exec(compile(rewritten(SOURCE, fake), "fake", "exec"), scope)
    target = (
        scope["Box"]()
        if name == "method"
        else scope[name]
        if name != "build"
        else scope["Box"].build
    )
    return (getattr(target, name) if name == "method" else target)(*args)


def test_each_fake_rewrites_every_function_body() -> None:
    assert rewritten(SOURCE, EMPTY) == ""
    assert run("every function returns None", "plain", 1, 2) is None
    assert run("every function returns 0", "plain", 1, 2) == 0
    assert run("every function returns an empty string", "plain", 1, 2) == ""
    assert run("every function returns an empty list", "plain", 1, 2) == []
    assert run("every function returns True", "plain", 1, 2) is True
    assert run("every function returns False", "plain", 1, 2) is False
    with pytest.raises(NotImplementedError):
        run("every function raises NotImplementedError", "plain", 1, 2)


def test_the_identity_fake_returns_the_first_argument_but_not_self() -> None:
    assert run(IDENTITY, "plain", 7, 8) == 7
    assert run(IDENTITY, "method", "item") == "item"
    assert run(IDENTITY, "build", "first") == "first"


def test_module_level_code_survives() -> None:
    assert "LIMIT = 3" in rewritten(SOURCE, "every function returns None")
    assert "async def waiting" in rewritten(SOURCE, "every function returns None")


def test_source_that_is_not_python_is_refused() -> None:
    with pytest.raises(SyntaxError):
        rewritten("def (:\n", "every function returns None")
