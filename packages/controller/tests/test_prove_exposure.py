from pathlib import Path
from typing import Any

import pytest
from check_support import definition, sh

from relay_controller.prove_exposure import exposure
from relay_domain.manifest import Task

TRACKED = frozenset(
    {
        "tests/x.py",
        "tests/y.py",
        "scripts/check.py",
        "run.sh",
        "src/lib.py",
        "src/data.txt",
        "docs/guide.md",
        "pyproject.toml",
        "checks/helper.sh",
    }
)
HELD = {"other": {"checks/hidden.sh": Path("/held/hidden.sh")}}


def task(*writable: str) -> Task:
    return Task.model_validate(
        {
            "id": "api",
            "kind": "code",
            "environment": "shell@project",
            "goal": "Do it.",
            "writable_paths": list(writable),
            "model_budget_usd": "1.00",
            "route_policy": "small-code@1",
            "acceptance_checks": ["unit"],
        }
    )


def judged(
    argv: tuple[str, ...], writable: tuple[str, ...], protected: tuple[str, ...] = (), **fields: Any
) -> tuple[str | None, str | None, bool]:
    item = definition(*argv, protected_paths=list(protected), **fields)
    found = exposure(task(*writable), item, [item], HELD, TRACKED)
    return found.exposed, found.unknown, found.covered


@pytest.mark.parametrize(
    ("argv", "writable", "protected", "exposed", "covered"),
    [
        (("pytest", "tests/x.py"), ("tests/**",), (), True, False),
        (("pytest", "tests/x.py::test_a"), ("tests/**",), (), True, False),
        (("pytest", "tests/x.py"), ("src/**",), ("tests/**", "pyproject.toml"), False, True),
        (("pytest", "tests/x.py"), ("src/**",), ("docs/**",), False, False),
        (("pytest", "tests"), ("tests/**",), ("tests/**",), False, False),
        (("pytest", "tests"), ("src/**",), ("tests/**", "pyproject.toml"), False, True),
        (("pytest", "tests"), ("tests/y.py",), ("tests/x.py",), True, False),
        (("pytest", "--rootdir=src", "tests/x.py"), ("src/**",), ("tests/**",), True, False),
        (("python", "scripts/check.py"), ("scripts/**",), ("docs/**",), True, False),
        (("python", "scripts/check.py"), ("src/**",), ("scripts/**",), False, True),
        (("sh", "run.sh"), ("*.sh",), ("docs/**",), True, False),
        (("./run.sh",), ("*.sh",), (), True, False),
        (("grep", "-q", "reach", "src/data.txt"), ("src/**",), (), True, False),
        (("python", "-m", "scripts.check"), ("src/**",), ("scripts/**",), False, True),
        (("sh", "checks/hidden.sh"), ("checks/**",), (), False, False),
        (("uv", "run", "pytest", "tests/x.py"), ("tests/**",), (), True, False),
        (("pytest", "tests/x.py"), (".github/**",), (), False, False),
    ],
)
def test_what_a_check_runs_is_exposed_when_the_worker_may_write_it(
    argv: tuple[str, ...],
    writable: tuple[str, ...],
    protected: tuple[str, ...],
    exposed: bool,
    covered: bool,
) -> None:
    found, _, pinned = judged(argv, writable, protected)
    assert (found is not None, pinned) == (exposed, covered)


def test_the_reason_names_the_path_the_worker_may_write() -> None:
    found, _, _ = judged(("python", "scripts/check.py"), ("scripts/**",))
    assert found == "it runs or reads scripts/check.py, which the worker may write"


@pytest.mark.parametrize(
    "script",
    [
        "cd src && pytest",
        "pytest $(ls tests)",
        "pytest tests/*.py",
        "pytest tests > out.txt",
        "export A=1; pytest",
    ],
)
def test_a_shell_script_that_hides_what_runs_is_unknown(script: str) -> None:
    _, unknown, _ = judged(("sh", "-c", script), ("src/**",), ("tests/**",))
    assert unknown is not None


def test_a_simple_shell_script_is_read_word_by_word() -> None:
    item = sh("pytest tests/x.py && pytest tests/y.py", protected_paths=["tests/**"])
    found = exposure(task("src/**"), item, [item], {}, TRACKED)
    assert (found.exposed, found.unknown) == (None, None)
    open_item = sh("pytest tests/x.py && sh run.sh")
    assert exposure(task("run.sh"), open_item, [open_item], {}, TRACKED).exposed is not None


@pytest.mark.parametrize(
    "argv",
    [("make", "test"), ("npm", "test"), ("cargo", "test"), ("python", "-c", "print(1)")],
)
def test_a_program_that_reads_files_it_does_not_name_is_unknown(argv: tuple[str, ...]) -> None:
    _, unknown, _ = judged(argv, ("src/**",))
    assert unknown is not None


def test_another_checks_protection_covers_what_this_check_runs() -> None:
    mine = definition("pytest", "tests/x.py")
    other = definition("true", protected_paths=["tests/**", "pyproject.toml"])
    found = exposure(task("src/**"), mine, [mine, other], {}, TRACKED)
    assert (found.exposed, found.covered) == (None, True)


def test_a_path_held_out_by_a_check_is_not_exposed() -> None:
    item = definition("sh", "checks/hidden.sh")
    found = exposure(task("checks/**"), item, [item], HELD, TRACKED)
    assert found.exposed is None
