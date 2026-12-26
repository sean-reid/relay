"""The configuration pytest read, printed by the plugin on the check's own run: through real
pytest in a shell that changes directory, and through the judgment of its lines."""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from check_support import definition

from relay_controller.check_result import Executed
from relay_controller.checks import run_check
from relay_controller.evidence_pytest_config import (
    MARKER,
    MODULE,
    PASSED_AS,
    PLUGIN_DIR,
    PRELUDE_STATUS,
    WRITE,
    Reading,
    judge,
    reading,
    relaxable,
    reports,
)
from relay_controller.ran_tests import MAX_LOG_BYTES
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord

TOKEN = "f" * 32
READ = Reading(TOKEN)
READ.isolated = False
SECTION = '[tool.pytest.ini_options]\naddopts = "-q"\n'
TEST = "def test_a():\n    assert 1 == 1\n"
SHELL = "cd sub && pytest -q"


def line(**fields: object) -> dict[str, object]:
    report = {"plugin": READ.plugin, "rootdir": "sub", "inifile": "sub/pyproject.toml"}
    return report | fields


def stored(path: Path, *found: dict[str, object], token: str = TOKEN) -> Path:
    path.write_text("".join(f"\n{MARKER} {token} {json.dumps(item)}\n" for item in found))
    return path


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
    ("found", "touched", "wrong"),
    [
        ([line()], (), None),
        ([line()], None, None),
        ([line()], ("sub/pyproject.toml",), ("sub/pyproject.toml", True)),
        ([line(inifile=None)], ("sub/tox.ini",), ("sub/tox.ini", True)),
        ([line(inifile=None)], ("other/tox.ini",), None),
        ([line(inifile=None, rootdir=".")], ("setup.cfg",), ("setup.cfg", True)),
        ([line(inifile="pytest.ini", rootdir=".")], ("sub/pyproject.toml",), None),
        ([line(), line(inifile="pytest.ini")], ("pytest.ini",), ("pytest.ini", True)),
        ([], (), ("pytest passed without printing the configuration it read", False)),
        (
            [line(plugin="/work/x")],
            (),
            ("the report plugin that ran is not the one relay mounted", False),
        ),
        (
            [line()],
            (f"a/{MODULE}/x.py",),
            (f"the attempt wrote a/{MODULE}/x.py, which would replace the report plugin", False),
        ),
    ],
)
def test_the_judgment_of_a_report(
    found: list[dict[str, object]], touched: tuple[str, ...] | None, wrong: tuple[str, bool] | None
) -> None:
    assert judge(found, READ, touched) == wrong


def test_a_line_behind_another_nonce_is_not_a_report(tmp_path: Path) -> None:
    log = stored(tmp_path / "log", line(), token="0" * 32)
    assert reports(log, TOKEN) == []
    assert len(reports(log, "0" * 32) or []) == 1


def test_a_run_whose_variables_the_runner_never_took_is_not_judged_as_a_pass() -> None:
    never = Reading(TOKEN)
    found = judge([line()], never, ())
    assert found is not None
    assert "did not load its pytest plugin" in found[0]


@pytest.mark.parametrize(
    ("argv", "loads"),
    [
        (("make", "test"), False),
        (("pytest", "--version"), False),
        (("pytest", "-h"), False),
        (("pytest", "-q"), True),
        (("pytest", "-p", "no:cacheprovider", "--", "tests"), True),
        (("pytest", "--", "--version"), True),
        (("pytest", "-vk", "name"), True),
        (("sh", "-c", "cd sub && pytest -q"), True),
        (("bash", "-lc", "cd sub && pytest -q"), True),
        (("env", "sh", "-ec", "pytest"), True),
        (("timeout", "60", "bash", "-c", "pytest"), True),
        (("xargs", "sh", "-c", "pytest"), False),
        (("script", "pytest src"), False),
    ],
)
def test_the_plugin_loads_into_the_checks_the_recogniser_names(
    argv: tuple[str, ...], loads: bool
) -> None:
    assert (reading(argv) is not None) == loads


def test_a_forged_line_that_names_another_plugin_fails_alone_and_beside_the_real_one() -> None:
    forged = line(plugin="/work/relay_pytest_report")
    assert judge([forged], READ, ()) == (
        "the report plugin that ran is not the one relay mounted",
        False,
    )
    assert judge([line(), forged], READ, ()) is not None
    assert judge([forged, line()], READ, ()) is not None


@pytest.mark.parametrize(
    "name", [f"{MODULE}.pyc", f"{MODULE}.cpython-312-darwin.so", f"{MODULE}.pyd"]
)
def test_a_compiled_module_with_the_plugins_name_is_a_shadow_too(name: str) -> None:
    found = judge([line()], READ, (f"a/{name}",))
    assert found is not None
    assert "would replace the report plugin" in found[0]


def test_a_check_with_no_touched_paths_known_still_needs_its_line(tmp_path: Path) -> None:
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION})
    found, _ = check(tree, tmp_path, None)
    assert found.outcome is CheckOutcome.PASSED
    assert judge([], READ, None) is not None


def test_a_conftest_that_floods_the_log_at_import_cannot_push_the_line_out_of_sight(
    tmp_path: Path,
) -> None:
    flood = f"print('x' * {MAX_LOG_BYTES + 1}, flush=True)\n"
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION, "conftest.py": flood})
    found, _ = check(tree, tmp_path, ("sub/pyproject.toml",), "cd sub && pytest -q -s")
    assert found.outcome is CheckOutcome.FAILED
    assert "pytest read a configuration file the attempt wrote" in found.detail
    found, _ = check(tree, tmp_path / "again", (), "cd sub && pytest -q -s")
    assert found.outcome is CheckOutcome.PASSED


def test_a_log_over_the_size_limit_is_still_judged_from_its_head(tmp_path: Path) -> None:
    noisy = "def test_noisy():\n    print('x' * (MAX_LOG_BYTES + 1))\n"
    noisy = noisy.replace("MAX_LOG_BYTES", str(MAX_LOG_BYTES))
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION, "test_noisy.py": noisy})
    found, _ = check(tree, tmp_path, ("sub/pyproject.toml",), "cd sub && pytest -q -s")
    assert found.outcome is CheckOutcome.FAILED
    assert (
        "pytest read a configuration file the attempt wrote, in sub/pyproject.toml" in found.detail
    )


def test_the_judgment_fails_the_check_in_warn_mode_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "warn")
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION})
    found, _ = check(tree, tmp_path, ("sub/pyproject.toml",))
    assert found.outcome is CheckOutcome.FAILED


def test_the_off_mode_still_loads_the_plugin_and_fails_a_written_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "off")
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION})
    found, _ = check(tree, tmp_path, ("sub/pyproject.toml",))
    assert found.outcome is CheckOutcome.FAILED
    found, _ = check(tree, tmp_path / "again", ())
    assert found.outcome is CheckOutcome.PASSED


def test_a_conftest_that_clears_the_inifile_after_the_report_does_not_hide_it(
    tmp_path: Path,
) -> None:
    clears = "def pytest_configure(config):\n    config._inipath = None\n"
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION, "conftest.py": clears})
    found, _ = check(tree, tmp_path, ("sub/pyproject.toml",))
    assert found.outcome is CheckOutcome.FAILED


def test_a_check_that_is_not_pytest_gets_none_of_the_plugin_variables(tmp_path: Path) -> None:
    found, log = check(tmp_path, tmp_path / "x", None, "env | sort")
    assert found.outcome is CheckOutcome.PASSED
    assert "RELAY_PYTEST" not in log
    assert "PYTEST_ADDOPTS" not in log


class Silent:
    """A runner that passes without taking the plugin's variables."""

    isolated = False

    def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
        log.write_text("1 passed in 0.01s\n")
        return Executed(CheckOutcome.PASSED, 0, "")


def test_a_pytest_check_whose_runner_never_took_the_variables_fails_with_a_clear_line(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "t"
    tree.mkdir()
    found = run_check(
        definition("pytest", "-q"), tree, "c" * 40, tmp_path / "run", "evidence", Silent()
    )
    assert found.outcome is CheckOutcome.FAILED
    assert "did not load its pytest plugin" in found.detail


@pytest.mark.parametrize(
    ("script", "relaxed"),
    [
        ("cd sub && pytest -q", True),
        ("pytest -q", True),
        ("FOO=1 pytest -q", True),
        ("cd sub && timeout 60 pytest -q", True),
        ("cd sub && pytest -q | tee out.txt", False),
        ("cd sub && pytest -q && cp a b", False),
        ("cd sub && echo x > out && pytest -q", False),
        ("tox -e py && pytest -q", False),
        ("./scripts/test && pytest -q", False),
        ("make test && pytest -q", False),
        ("pytest a && pytest b", False),
        ("pytest a || pytest b", False),
        ("pytest a; pytest b", False),
        ("cd a && cd b && pytest -q", False),
        ("cd sub; pytest -q", False),
        ("pytest -q\ntox", False),
        ("pytest -q > out.txt", False),
        ("pytest $(find . -name tests)", False),
        ("pytest --version", False),
        ("pytest -hq", False),
        ("pytest -kh", True),
        ("PYTHONPATH=src pytest", False),
        ("env -i pytest", False),
        ("python -I -m pytest", False),
        ("python -Em pytest", False),
        ("export PYTEST_ADDOPTS=-q; pytest", False),
    ],
)
def test_init_relaxes_only_for_one_pytest_session_as_one_command(
    script: str, relaxed: bool
) -> None:
    assert relaxable(("sh", "-c", script)) is relaxed


@pytest.mark.parametrize(
    "script",
    [
        "cd sub && PYTHONPATH=src pytest -q",
        "cd sub && env PYTEST_ADDOPTS=-q pytest -q",
        'cd sub && env -i PATH="$PATH" pytest -q',
        "cd sub && python -I -m pytest -q",
        "cd sub && python -E -m pytest -q",
    ],
)
def test_an_argv_that_replaces_or_ignores_the_variables_loads_no_plugin_and_is_not_judged(
    tmp_path: Path, script: str
) -> None:
    assert reading(("sh", "-c", script)) is None
    tree = tree_with(tmp_path / "t", {"pyproject.toml": SECTION})
    found, _ = check(tree, tmp_path, ("sub/pyproject.toml",), script)
    assert found.outcome is CheckOutcome.PASSED


def test_a_second_session_that_overwrites_the_plugin_and_forges_a_line_keeps_the_cover() -> None:
    forge = 'python -c \'open("x", "w")\' && pytest -q'
    assert not relaxable(("sh", "-c", f"{forge} && pytest -q"))
    assert not relaxable(("sh", "-c", "pytest a && pytest b"))


def test_a_report_line_over_the_chunk_size_is_ignored_and_the_real_line_still_found(
    tmp_path: Path,
) -> None:
    log = tmp_path / "log"
    big = f"{MARKER} {TOKEN} {json.dumps({'plugin': 'x' * (2 << 20)})}\n"
    log.write_text(big + f"{MARKER} {TOKEN} {json.dumps(line())}\n")
    assert reports(log, TOKEN) == [line()]


def test_the_prelude_maps_only_its_own_failure_to_its_status() -> None:
    good = base64.b64encode(b"X = 1\n").decode()

    def status(source: str, script: str) -> int:
        env = {"PATH": os.environ["PATH"], PASSED_AS: source}
        done = subprocess.run(["sh", "-c", WRITE, "sh", "sh", "-c", script], env=env)
        return done.returncode

    assert status(good, "exit 0") == 0
    assert status(good, "exit 7") == 7
    assert status(good, f"exit {PRELUDE_STATUS}") == 1
    assert status("!", "exit 0") == PRELUDE_STATUS
