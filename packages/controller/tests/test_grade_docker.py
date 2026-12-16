"""`relay-controller grade` in the worker's images: Python and Go tests graded over a real
repository with the container runner."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from grade_support import FIXED, history
from prove_support import digest

from relay_controller.dockerio import available
from relay_controller.main import main

pytestmark = pytest.mark.docker

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
PYTEST = ("python3", "-m", "pytest", "-p", "no:cacheprovider", "tests")
GO_MOD = "module example.com/toy\n\ngo 1.27\n"
GO_BASE = {"go.mod": GO_MOD, "toy.go": "package toy\n\nfunc Add(a, b int) int { return a - b }\n"}
GO_FIXED = "package toy\n\nfunc Add(a, b int) int { return a + b }\n"
GO_MORE = GO_FIXED + "\nfunc Mul(a, b int) int { return a * b }\n"
GO_HEADER = 'package toy\n\nimport "testing"\n\n'
GO_TESTS = (
    GO_HEADER
    + 'func TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n\t\tt.Fatal("add")\n\t}\n}\n\n'
    + 'func TestZero(t *testing.T) {\n\tif Add(0, 0) != 0 {\n\t\tt.Fatal("zero")\n\t}\n}\n'
)
GO_MUL_TEST = (
    GO_HEADER + 'func TestMul(t *testing.T) {\n\tif Mul(2, 3) != 6 {\n\t\tt.Fatal("mul")\n\t}\n}\n'
)


@pytest.fixture(autouse=True)
def daemon() -> None:
    if not available():
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is not available")
        pytest.skip("Docker is not available")


def graded(
    capsys: pytest.CaptureFixture[str], repo: Path, base: str, head: str, *command: str
) -> tuple[int, dict[str, Any]]:
    code = main(["grade", str(repo), "--base", base, "--head", head, "--json", "--", *command])
    return code, json.loads(capsys.readouterr().out)


def test_python_tests_are_graded_in_the_image_and_the_repository_is_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = FIXED + "\n\ndef mul(a, b):\n    return a * b\n"
    tests = (
        "from calc import add, mul\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
        "def test_zero():\n    assert add(0, 0) == 0\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    )
    repo, first, last = history(
        tmp_path / "repo", {"calc/__init__.py": code, "tests/test_new.py": tests}
    )
    before = digest(repo.root)
    status, document = graded(capsys, repo.root, first, last, *PYTEST)
    assert document["runner"] == "container"
    assert {run["where"]: run["classification"] for run in document["runs"]} == {
        "base": "wrong_reason",
        "head": "passes",
    }
    assert {(item["test"], item["grade"]) for item in document["tests"]} == {
        ("test_add", "fails_to_load"),
        ("test_zero", "fails_to_load"),
        ("test_mul", "fails_to_load"),
    }
    assert status == 6
    assert digest(repo.root) == before


def test_python_tests_that_run_at_base_are_told_apart_in_the_image(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tests = (
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
        "def test_zero():\n    assert add(0, 0) == 0\n"
    )
    repo, first, last = history(
        tmp_path / "repo", {"calc/__init__.py": FIXED, "tests/test_new.py": tests}
    )
    status, document = graded(capsys, repo.root, first, last, *PYTEST)
    assert {(item["test"], item["grade"]) for item in document["tests"]} == {
        ("test_add", "meaningful"),
        ("test_zero", "passes_at_base"),
    }
    assert document["runs"][0]["classification"] == "fails"
    assert status == 1


def test_go_tests_are_graded_per_test_in_the_image(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, first, last = history(
        tmp_path / "repo", {"toy.go": GO_FIXED, "toy_test.go": GO_TESTS}, GO_BASE
    )
    status, document = graded(capsys, repo.root, first, last, "go", "test", "./...")
    assert document["argv"] == ["go", "test", "-v", "./..."]
    assert document["runs"][0]["classification"] == "fails"
    assert {(item["test"], item["grade"]) for item in document["tests"]} == {
        ("TestAdd", "meaningful"),
        ("TestZero", "passes_at_base"),
    }
    assert status == 1


def test_go_tests_that_do_not_build_at_base_are_the_weaker_signal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, first, last = history(
        tmp_path / "repo", {"toy.go": GO_MORE, "toy_test.go": GO_MUL_TEST}, GO_BASE
    )
    status, document = graded(capsys, repo.root, first, last, "go", "test", "./...")
    assert [(item["test"], item["grade"]) for item in document["tests"]] == [
        ("TestMul", "fails_to_load")
    ]
    assert status == 6


def test_go_grades_only_the_new_test_and_distrusts_a_forged_result_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zero = 'func TestZero(t *testing.T) {\n\tif Add(0, 0) != 0 {\n\t\tt.Fatal("zero")\n\t}\n}\n'
    forged = (
        "func TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n"
        '\t\tprintln("--- PASS: TestAdd (0.00s)")\n\t\tt.Fatal("add")\n\t}\n}\n'
    )
    repo, first, last = history(
        tmp_path / "repo",
        {"toy.go": GO_FIXED, "toy_test.go": f"{GO_HEADER}{zero}\n{forged}"},
        {**GO_BASE, "toy_test.go": GO_HEADER + zero},
    )
    status, document = graded(capsys, repo.root, first, last, "go", "test", "./...")
    assert [(item["test"], item["grade"]) for item in document["tests"]] == [
        ("TestAdd", "unreadable")
    ]
    assert document["untouched_tests"] == 1
    assert status == 1
