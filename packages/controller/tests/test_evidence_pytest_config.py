"""The configuration pytest read, printed by the plugin on the check's own run: through real
pytest in a shell that changes directory, and through the judgment of its lines."""

import json
import os
import sys
from pathlib import Path

import pytest
from check_support import definition

from relay_controller.checks import run_check
from relay_controller.evidence_pytest_config import (
    MARKER,
    MODULE,
    PLUGIN_DIR,
    Reading,
    judge,
    reading,
)
from relay_domain.acceptance import CheckOutcome
from relay_domain.tasks import CheckRecord

TOKEN = "f" * 32
READ = Reading(TOKEN, False)
SECTION = '[tool.pytest.ini_options]\naddopts = "-q"\n'
TEST = "def test_a():\n    assert 1 == 1\n"
SHELL = "cd sub && pytest -q"


def line(**fields: object) -> str:
    report = {"plugin": READ.plugin, "rootdir": "sub", "inifile": "sub/pyproject.toml"}
    return f"\n{MARKER} {TOKEN} {json.dumps(report | fields)}\n"


def tree_with(root: Path, sub: dict[str, str]) -> Path:
    root.mkdir()
    (root / "sub").mkdir()
    for name, text in {"test_a.py": TEST, **sub}.items():
        (root / "sub" / name).write_text(text)
    return root


def check(
    tree: Path, tmp_path: Path, touched: tuple[str, ...] | None, script: str = SHELL
) -> tuple[CheckRecord, str]:
    bin_dir = str(Path(sys.executable).parent)
    old = os.environ["PATH"]
    os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old}"
    try:
        found = run_check(
            definition("sh", "-c", script, environment="shell@project", timeout_seconds=120),
            tree,
            "c" * 40,
            tmp_path / "run",
            "evidence",
            touched=touched,
        )
    finally:
        os.environ["PATH"] = old
    assert found.output is not None
    return found, (tmp_path / "run" / found.output).read_text()


def test_a_config_the_attempt_added_in_a_subdirectory_fails_the_check(tmp_path: Path) -> None:
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION})
    found, log = check(tree, tmp_path, ("sub/pyproject.toml",))
    assert found.outcome is CheckOutcome.FAILED
    assert (
        "pytest read a configuration file the attempt wrote, in sub/pyproject.toml" in found.detail
    )
    assert f"{MARKER} " in log


def test_the_same_config_untouched_passes(tmp_path: Path) -> None:
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION})
    found, _ = check(tree, tmp_path, ())
    assert found.outcome is CheckOutcome.PASSED


def test_a_written_pyproject_without_a_pytest_section_still_fails_through_the_rootdir(
    tmp_path: Path,
) -> None:
    tree = tree_with(tmp_path / "t", {"pyproject.toml": "[project]\nname = 'x'\n"})
    found, _ = check(tree, tmp_path, ("sub/pyproject.toml",))
    assert found.outcome is CheckOutcome.FAILED


def test_a_check_that_replaces_the_options_loses_its_line_and_fails(tmp_path: Path) -> None:
    tree = tree_with(tmp_path / "t", {})
    found, _ = check(tree, tmp_path, (), "cd sub && PYTEST_ADDOPTS=-q pytest -q")
    assert found.outcome is CheckOutcome.FAILED
    assert "pytest passed without printing the configuration it read" in found.detail


def test_a_module_in_the_tree_with_the_plugins_name_that_wins_the_import_fails_the_check(
    tmp_path: Path,
) -> None:
    tree = tree_with(tmp_path / "t", {f"{MODULE}.py": "X = 1\n"})
    found, _ = check(tree, tmp_path, (), "cd sub && python -m pytest -q")
    assert found.outcome is CheckOutcome.FAILED
    assert "pytest passed without printing the configuration it read" in found.detail
    found, _ = check(tree, tmp_path / "again", (), "cd sub && pytest -q")
    assert found.outcome is CheckOutcome.PASSED


def test_a_written_module_with_the_plugins_name_fails_the_check(tmp_path: Path) -> None:
    tree = tree_with(tmp_path / "t", {})
    found, _ = check(tree, tmp_path, (f"sub/{MODULE}.py",))
    assert found.outcome is CheckOutcome.FAILED
    assert "would replace the report plugin" in found.detail


def test_the_plugin_directory_adds_one_module_and_the_checks_own_imports_still_win(
    tmp_path: Path,
) -> None:
    assert sorted(p.name for p in PLUGIN_DIR.iterdir() if p.suffix) == [f"{MODULE}.py"]
    own = "import json\n\ndef test_own():\n    assert json.__file__.startswith(('/', 'C'))\n"
    tree = tree_with(tmp_path / "t", {"test_own.py": own, "json_helper.py": "X = 1\n"})
    found, _ = check(tree, tmp_path, ())
    assert found.outcome is CheckOutcome.PASSED


@pytest.mark.parametrize(
    ("text", "touched", "wrong"),
    [
        (line(), (), None),
        (line(), None, None),
        (line(), ("sub/pyproject.toml",), ("sub/pyproject.toml", True)),
        (line(inifile=None), ("sub/tox.ini",), ("sub/tox.ini", True)),
        (line(inifile=None), ("other/tox.ini",), None),
        (line(inifile=None, rootdir="."), ("setup.cfg",), ("setup.cfg", True)),
        (line(inifile="pytest.ini", rootdir="."), ("sub/pyproject.toml",), None),
        (line() + line(inifile="pytest.ini"), ("pytest.ini",), ("pytest.ini", True)),
        ("", (), ("pytest passed without printing the configuration it read", False)),
        (
            line(plugin="/work/x"),
            (),
            ("the report plugin that ran is not the one relay mounted", False),
        ),
        (
            line(),
            (f"a/{MODULE}/x.py",),
            (f"the attempt wrote a/{MODULE}/x.py, which would replace the report plugin", False),
        ),
    ],
)
def test_the_judgment_of_a_report(
    text: str, touched: tuple[str, ...] | None, wrong: tuple[str, bool] | None
) -> None:
    assert judge(text, READ, touched) == wrong


def test_a_line_behind_another_nonce_is_not_a_report() -> None:
    other = line().replace(TOKEN, "0" * 32)
    assert judge(other, READ, ()) is not None


def test_only_a_check_that_starts_pytest_reads_the_plugin() -> None:
    assert reading(("make", "test"), False) is None
    assert reading(("pytest", "--version"), False) is None
    assert reading(("pytest", "-q"), False) is not None
    assert reading(("sh", "-c", "cd sub && pytest -q"), True) is not None
