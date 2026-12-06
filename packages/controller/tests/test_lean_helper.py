"""The worker's helper for compiling a Lean file with the project modules it imports."""

import importlib.util
import stat
from pathlib import Path
from types import ModuleType

import pytest

from relay_controller.environments import environment

IMAGE = Path(__file__).parents[3] / "images" / "lean"
HELPER = IMAGE / "relay-lean" / "compile_project.py"


@pytest.fixture
def helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setattr("sys.dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location("relay_lean_compile", HELPER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    log = tmp_path / "calls.log"
    fake = tmp_path / "lean"
    fake.write_text(
        f'#!/bin/sh\necho "$LEAN_PATH_EXTRA|$PWD|$*" >> {log}\n'
        'case "$*" in *Bad.lean*) exit 7;; esac\nexit 0\n'
    )
    fake.chmod(0o755)
    monkeypatch.setattr(module, "LEAN", str(fake))
    return module


def project(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "Lib").mkdir(parents=True)
    (root / "Lib/Defs.lean").write_text("import Mathlib\n")
    (root / "Lib/A.lean").write_text("-- import Hidden\nimport Lib.Defs\n")
    (root / "Lib/B.lean").write_text("import Lib.A\nimport Lib.Defs\nimport Mathlib.Tactic\n")
    (root / "Lib/Bad.lean").write_text("import Lib.Defs\n")
    return root


def calls(tmp_path: Path) -> list[list[str]]:
    lines = (tmp_path / "calls.log").read_text().splitlines()
    return [line.split("|", 2) for line in lines]


def test_the_imports_of_a_file_are_read_without_the_ones_in_comments(
    helper: ModuleType, tmp_path: Path
) -> None:
    root = project(tmp_path)
    assert helper.imports(root / "Lib/A.lean") == ["Lib.Defs"]
    assert helper.imports(root / "Lib/B.lean") == ["Lib.A", "Lib.Defs", "Mathlib.Tactic"]


def test_the_project_modules_come_before_the_modules_that_import_them(
    helper: ModuleType, tmp_path: Path
) -> None:
    root = project(tmp_path)
    assert helper.order(root, ["Lib.A", "Lib.Defs", "Mathlib.Tactic"]) == ["Lib.Defs", "Lib.A"]


def test_each_module_is_compiled_into_a_scratch_directory_and_then_the_file(
    helper: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path)
    monkeypatch.chdir(root)
    assert helper.main(["Lib/B.lean"]) == 0
    seen = calls(tmp_path)
    scratch = seen[0][0]
    assert "relay-lean-" in scratch
    assert {item[0] for item in seen} == {scratch}
    flags = [item[2] for item in seen]
    root_text = str(root.resolve())
    assert flags == [
        f"-DautoImplicit=false -R {root_text} -o {scratch}/Lib/Defs.olean {root_text}/Lib/Defs.lean",
        f"-DautoImplicit=false -R {root_text} -o {scratch}/Lib/A.olean {root_text}/Lib/A.lean",
        f"-DautoImplicit=false -R {root_text} {root_text}/Lib/B.lean",
    ]
    assert {item[1] for item in seen} == {str(root.resolve())}
    assert not Path(scratch).exists()


def test_a_file_with_no_project_imports_is_compiled_alone(
    helper: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path)
    monkeypatch.chdir(root)
    assert helper.main(["Lib/Defs.lean"]) == 0
    assert len(calls(tmp_path)) == 1


def test_a_module_that_fails_stops_the_run_with_its_status(
    helper: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path)
    (root / "Lib/C.lean").write_text("import Lib.Bad\n")
    monkeypatch.chdir(root)
    assert helper.main(["Lib/C.lean"]) == 7
    assert len(calls(tmp_path)) == 2


def test_another_root_can_be_given(
    helper: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert helper.main(["-R", str(root), str(root / "Lib/A.lean")]) == 0
    assert len(calls(tmp_path)) == 2


@pytest.mark.parametrize("argv", [[], ["a", "b"], ["Lib/Missing.lean"], ["-R"]])
def test_a_call_without_one_existing_file_is_a_usage_error(
    helper: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    monkeypatch.chdir(project(tmp_path))
    assert helper.main(argv) == 2


def test_the_image_links_the_helper_onto_the_path_and_the_note_names_it() -> None:
    dockerfile = (IMAGE / "Dockerfile").read_text()
    assert (
        "ln -s /opt/relay-lean/compile_project.py /usr/local/bin/relay-lean-compile" in dockerfile
    )
    assert HELPER.stat().st_mode & stat.S_IXUSR
    assert HELPER.read_text().startswith("#!/usr/bin/env python3\n")
    assert "relay-lean-compile FILE" in environment("lean@4.36.0").note
    assert "relay-lean-compile" not in environment("shell@project").note
