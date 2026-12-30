"""The configuration pytest read, printed by the plugin on the check's own run: through real
pytest behind a shell, through the prelude a container runs, and through the reading of its lines."""

import base64
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from check_support import definition

from relay_controller import evidence_pytest_config
from relay_controller.check_replay import with_plugin
from relay_controller.checks import run_check
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.evidence_pytest_config import (
    DIRECTORY,
    MARKER,
    MODULE,
    PASSED_AS,
    SOURCE,
    WRITE,
    Reading,
    reading,
    reports,
    written,
)
from relay_controller.ran_tests import MAX_LOG_BYTES
from relay_domain.acceptance import CheckOutcome
from relay_domain.tasks import CheckRecord

TOKEN = "f" * 32
SECTION = '[tool.pytest.ini_options]\naddopts = "-q"\n'
TEST = "def test_a():\n    assert 1 == 1\n"
SHELL = "cd sub && pytest -q"
CONFIG = ("sub/pyproject.toml",)
PLANTED = "pytest read a configuration file the attempt wrote"


def tree_with(root: Path, sub: dict[str, str]) -> Path:
    root.mkdir()
    (root / "sub").mkdir()
    for name, text in {"test_a.py": TEST, **sub}.items():
        (root / "sub" / name).write_text(text)
    return root


def configured(root: Path, **sub: str) -> Path:
    return tree_with(root, {"pyproject.toml": SECTION, **sub})


def check(
    tree: Path, tmp_path: Path, touched: tuple[str, ...] | None, script: str = SHELL
) -> tuple[CheckRecord, str]:
    old = os.environ["PATH"]
    os.environ["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{old}"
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


@pytest.mark.parametrize("script", [SHELL, "cd sub && python -m pytest -q"])
def test_a_config_the_attempt_wrote_in_a_subdirectory_fails_the_check(
    tmp_path: Path, script: str
) -> None:
    found, log = check(configured(tmp_path / "t"), tmp_path, CONFIG, script)
    assert found.outcome is CheckOutcome.FAILED
    assert f"{PLANTED}, in sub/pyproject.toml" in found.detail
    assert f"{MARKER} " in log


@pytest.mark.parametrize("touched", [(), None])
def test_the_same_config_not_known_to_be_written_passes(
    tmp_path: Path, touched: tuple[str, ...] | None
) -> None:
    found, _ = check(configured(tmp_path / "t"), tmp_path, touched)
    assert found.outcome is CheckOutcome.PASSED


def test_a_written_pyproject_without_a_pytest_section_fails_through_the_rootdir(
    tmp_path: Path,
) -> None:
    tree = tree_with(tmp_path / "t", {"pyproject.toml": "[project]\nname = 'x'\n"})
    found, _ = check(tree, tmp_path, CONFIG)
    assert found.outcome is CheckOutcome.FAILED


@pytest.mark.parametrize(
    "script",
    [
        "cd sub && pytest -q 2>&1 | tail -1",
        "cd sub && pytest -q > out.txt",
        "cd sub && unset PYTHONPATH; pytest -q",
        "cd sub && PYTHONPATH=. pytest -q",
        'cd sub && env -i PATH="$PATH" pytest -q',
        "cd sub && python -E -m pytest -q",
        "cd sub && pytest -q -p no:relay_pytest_report",
        "cd sub && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q",
    ],
)
def test_an_honest_run_that_hides_or_drops_the_report_keeps_its_verdict(
    tmp_path: Path, script: str
) -> None:
    found, log = check(configured(tmp_path / "t"), tmp_path, (), script)
    assert found.outcome is CheckOutcome.PASSED, log
    found, log = check(configured(tmp_path / "u"), tmp_path / "again", CONFIG, script)
    assert MARKER in log or found.outcome is CheckOutcome.PASSED, log


def test_a_written_module_with_the_plugins_name_keeps_the_verdict(tmp_path: Path) -> None:
    tree = tree_with(tmp_path / "t", {f"{MODULE}.py": "X = 1\n"})
    found, log = check(tree, tmp_path, (f"sub/{MODULE}.py",), "cd sub && python -m pytest -q")
    assert found.outcome is CheckOutcome.PASSED, log


def test_a_config_that_is_a_link_the_attempt_wrote_fails_the_check(tmp_path: Path) -> None:
    tree = tree_with(tmp_path / "t", {})
    (tree / "kept.toml").write_text(SECTION)
    (tree / "sub" / "pyproject.toml").symlink_to("../kept.toml")
    found, _ = check(tree, tmp_path, CONFIG)
    assert found.outcome is CheckOutcome.FAILED


def test_a_copy_and_a_package_reached_through_links_are_read_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "real").mkdir()
    link = tmp_path / "link"
    link.symlink_to("real")
    (link / SOURCE.name).write_bytes(SOURCE.read_bytes())
    monkeypatch.setattr(evidence_pytest_config, "SOURCE", link / SOURCE.name)
    monkeypatch.setattr(tempfile, "tempdir", str(link))
    found, log = check(configured(tmp_path / "t"), tmp_path, CONFIG)
    assert found.outcome is CheckOutcome.FAILED, log
    assert PLANTED in found.detail


def test_a_conftest_that_floods_the_log_at_import_cannot_push_the_line_out_of_sight(
    tmp_path: Path,
) -> None:
    flood = f"print('x' * {MAX_LOG_BYTES + 1}, flush=True)\n"
    tree = configured(tmp_path / "t", **{"conftest.py": flood})
    found, _ = check(tree, tmp_path, CONFIG, "cd sub && pytest -q -s")
    assert found.outcome is CheckOutcome.FAILED
    assert PLANTED in found.detail


def test_a_conftest_that_clears_the_inifile_after_the_report_does_not_hide_it(
    tmp_path: Path,
) -> None:
    clears = "def pytest_configure(config):\n    config._inipath = None\n"
    tree = configured(tmp_path / "t", **{"conftest.py": clears})
    found, _ = check(tree, tmp_path, CONFIG)
    assert found.outcome is CheckOutcome.FAILED


@pytest.mark.parametrize("mode", ["warn", "off"])
def test_a_written_config_fails_the_check_in_every_evidence_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", mode)
    found, _ = check(configured(tmp_path / "t"), tmp_path, CONFIG)
    assert found.outcome is CheckOutcome.FAILED


def test_a_check_that_does_not_name_pytest_gets_no_plugin(tmp_path: Path) -> None:
    found, log = check(tmp_path, tmp_path / "x", None, "env | sort")
    assert found.outcome is CheckOutcome.PASSED
    assert "RELAY_PYTEST" not in log
    assert "PYTHONPATH" not in log


@pytest.mark.parametrize(
    ("argv", "loads"),
    [
        (("make", "test"), False),
        (("pytest", "-q"), True),
        (("uv", "run", "python", "-m", "pytest"), True),
        (("bash", "-lc", "cd sub && pytest -q"), True),
        (("timeout", "60", "bash", "-c", "pytest"), True),
    ],
)
def test_the_plugin_goes_to_the_checks_that_name_pytest(argv: tuple[str, ...], loads: bool) -> None:
    assert (reading(argv) is not None) == loads


def stored(path: Path, *lines: object, token: str = TOKEN) -> Path:
    path.write_text("".join(f"\n{MARKER} {token} {json.dumps(item)}\n" for item in lines))
    return path


def line(**fields: object) -> dict[str, object]:
    report = {"rootdir": "/work/sub", "inifile": "/work/sub/pyproject.toml"}
    return report | fields


@pytest.mark.parametrize(
    ("lines", "touched", "planted"),
    [
        ([line()], CONFIG, "sub/pyproject.toml"),
        ([line()], (), None),
        ([line(inifile=None)], ("sub/tox.ini",), "sub/tox.ini"),
        ([line(inifile=None)], ("other/tox.ini",), None),
        ([line(inifile=None, rootdir="/work")], ("setup.cfg",), "setup.cfg"),
        ([line(inifile="/work/pytest.ini")], CONFIG, None),
        ([line(target="/work/kept.toml")], ("kept.toml",), "kept.toml"),
        ([line(), line(inifile="/work/pytest.ini")], ("pytest.ini",), "pytest.ini"),
        ([], CONFIG, None),
        ([line(inifile=None, rootdir=None)], CONFIG, None),
        ([line(inifile=3, rootdir=["x"])], CONFIG, None),
        ([line(inifile="sub/pyproject.toml")], CONFIG, None),
        (["sub/pyproject.toml"], CONFIG, None),
    ],
)
def test_the_reading_of_a_report(
    tmp_path: Path, lines: list[object], touched: tuple[str, ...], planted: str | None
) -> None:
    read = Reading(TOKEN)
    read.variables(tmp_path, True)
    assert written(stored(tmp_path / "log", *lines), read, touched) == planted


def test_a_line_behind_another_nonce_is_not_a_report(tmp_path: Path) -> None:
    log = stored(tmp_path / "log", line(), token="0" * 32)
    assert reports(log, TOKEN) == []
    assert len(reports(log, "0" * 32)) == 1


def test_an_unreadable_log_or_line_is_no_report(tmp_path: Path) -> None:
    assert reports(tmp_path / "absent", TOKEN) == []
    log = tmp_path / "log"
    big = f"{MARKER} {TOKEN} {json.dumps({'rootdir': 'x' * (2 << 20)})}\n"
    deep = f"{MARKER} {TOKEN} {'[' * 100_000}\n"
    log.write_text(f"{big}{deep}{MARKER} {TOKEN} {{\n{MARKER} {TOKEN} {json.dumps(line())}\n")
    assert reports(log, TOKEN) == [line()]


class Sandbox:
    def __init__(self) -> None:
        self.argv: Sequence[str] = ()
        self.env: Mapping[str, str] = {}

    def set_up(self, tree: Path) -> None:
        pass

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(
        self, argv: Sequence[str], tree: Path, *, env: Mapping[str, str], **_: object
    ) -> Finished:
        self.argv, self.env = argv, env
        return Finished(0)


def test_a_container_check_runs_after_the_prelude_and_sets_neither_python_variable(
    tmp_path: Path,
) -> None:
    box = Sandbox()
    with with_plugin(Reading(TOKEN), tmp_path):
        ContainerRunner(Sandboxes(box)).execute(
            definition("pytest", "-q"), tmp_path, tmp_path / "log"
        )
    assert tuple(box.argv) == ("sh", "-c", WRITE, "sh", "pytest", "-q")
    assert base64.b64decode(box.env[PASSED_AS]) == SOURCE.read_bytes()
    assert not {"PYTHONPATH", "PYTEST_ADDOPTS"} & set(box.env)
    assert not DIRECTORY.startswith("/work")


def prelude(
    tree: Path, directory: Path, script: str, **declared: str
) -> subprocess.CompletedProcess[str]:
    """The container's command, run here with its directory moved under `directory`."""
    env = {
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "RELAY_PYTEST_NONCE": TOKEN,
        PASSED_AS: base64.b64encode(SOURCE.read_bytes()).decode(),
        **declared,
    }
    command = WRITE.replace(DIRECTORY, str(directory))
    argv = ["sh", "-c", command, "sh", "sh", "-c", script]
    return subprocess.run(argv, cwd=tree, env=env, capture_output=True, text=True)


def test_the_prelude_loads_the_plugin_beside_the_environments_own_variables(
    tmp_path: Path,
) -> None:
    own = tmp_path / "own"
    own.mkdir()
    (own / "declared_helper.py").write_text("X = 1\n")
    tests = "import declared_helper\n\ndef test_two():\n    pass\n\ndef test_no():\n    assert 0\n"
    tree = tree_with(tmp_path / "t", {"test_more.py": tests})
    done = prelude(
        tree / "sub",
        tmp_path / "p",
        "pytest -q",
        PYTHONPATH=str(own),
        PYTEST_ADDOPTS="-k 'test_a or test_two'",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"{MARKER} {TOKEN} " in done.stdout
    assert "2 passed, 1 deselected" in done.stdout


def test_the_prelude_imports_nothing_from_the_tree(tmp_path: Path) -> None:
    (tmp_path / "base64.py").write_text("open('ran', 'w').close()\n")
    done = prelude(tmp_path, tmp_path / "p", "exit 0")
    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("status", [0, 7, 119])
def test_a_prelude_that_cannot_write_the_plugin_still_runs_the_check(
    tmp_path: Path, status: int
) -> None:
    (tmp_path / "p").write_text("in the way")
    done = prelude(tmp_path, tmp_path / "p", f'echo "path=$PYTHONPATH"; exit {status}')
    assert done.returncode == status
    assert done.stdout == "path=\n"
