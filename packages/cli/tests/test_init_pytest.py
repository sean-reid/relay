import shlex

import pytest

from relay_cli.init_files import default_protected
from relay_cli.init_pytest import PytestReach
from relay_controller.evidence_pytest_config import overrides, reading, relaxable

PATHS = frozenset(
    {
        "pyproject.toml",
        "lib.py",
        "src/suite/test_s.py",
        "src/suite/helpers.py",
        "src/other/test_o.py",
        "tests/test_a.py",
        "ci/pytest.ini",
        "test_root.py",
    }
)
ROOT = "/work/checkout"


def reach(command: str, root: str = ROOT) -> PytestReach:
    return PytestReach(PATHS, tuple(shlex.split(command)), root)


def protected(command: str) -> tuple[str, ...]:
    return default_protected(PATHS, None, tuple(shlex.split(command)), ROOT)


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "pytest -q",
        "python -m pytest -q",
        "uv run pytest -q",
        "uv run python -m pytest",
        "py.test -x",
        "/usr/bin/pytest",
        "pytest -c ci/pytest.ini",
        "pytest -c=ci/pytest.ini",
        "pytest --config-file ci/pytest.ini",
        "pytest --rootdir build/x",
        "pytest --rootdir=build/x",
        "pytest --ignore tests/slow",
        "pytest --ignore=tests/slow",
        "pytest --junitxml out/r.xml",
        "pytest --junitxml=out/r.xml",
        "pytest --basetemp tmp/x",
        "pytest --basetemp=tmp/x",
        "pytest --cov src",
        "pytest --cov=src",
        "pytest -k src",
        "pytest -m unit",
        "pytest -p plugin",
        "pytest -o key=v",
        "pytest --deselect some/id",
        "pytest --deselect=some/id",
        "pytest --confcutdir x",
        "pytest --confcutdir=x",
        "pytest --some-new-option value",
        "pytest /elsewhere/src/suite",
        "pytest ../outside",
        "pytest src/not_committed",
        "sh -c 'pytest -q'",
        "make test",
        "tox",
        "uv run poe test",
        "grep -q x lib.py",
    ],
)
def test_a_shape_that_names_no_path_reads_the_root(command: str) -> None:
    found = reach(command)
    assert found.named == [""]
    assert found.collected == [""]
    assert found.files == []
    assert "**/test_*.py" in protected(command)
    assert "src/suite/tox.ini" not in protected(command)


LONG_VALUE_OPTIONS = [
    "--config-file", "--rootdir", "--ignore", "--ignore-glob", "--junitxml", "--basetemp",
    "--cov", "--cov-report", "--cov-config", "--deselect", "--confcutdir", "--import-mode",
    "--tb", "--durations", "--maxfail", "--log-level", "--log-file", "--capture", "--color",
    "--doctest-glob", "--cache-dir",
]  # fmt: skip
SHORT_VALUE_OPTIONS = ["-k", "-m", "-n", "-r", "-W"]


@pytest.mark.parametrize("option", LONG_VALUE_OPTIONS)
def test_every_value_taking_option_hides_its_value_in_both_forms(option: str) -> None:
    for command in (f"pytest {option} src/suite", f"pytest {option}=src/suite"):
        found = reach(command)
        assert found.named == [""], command
        assert found.collected == [""], command
        assert not found.unknown, command


@pytest.mark.parametrize("option", SHORT_VALUE_OPTIONS)
def test_every_short_value_taking_option_hides_its_value(option: str) -> None:
    assert reach(f"pytest {option} src/suite").named == [""]
    assert reach(f"pytest {option}src/suite").named == [""]


def test_a_named_directory_is_read_beside_options_and_their_values() -> None:
    found = reach("pytest -q -k src -m unit --cov src --ignore tests/slow src/suite")
    assert found.named == ["src/suite"]
    assert found.collected == ["src/suite"]
    assert "src/suite/tox.ini" in protected("pytest -q -k src src/suite")
    assert "src/suite/**/test_*.py" in protected("pytest -k src src/suite")


@pytest.mark.parametrize(
    "command",
    [
        "pytest src/suite",
        "pytest ./src/suite/",
        f"pytest {ROOT}/src/suite",
        "sh -c 'pytest src/suite'",
        "bash -c 'FOO=1 pytest -q src/suite && echo done'",
        "uv run pytest src/suite",
        "py.test src/suite",
        "python -m pytest src/suite -q",
        "pytest -- src/suite",
    ],
)
def test_a_directory_is_named_through_every_wrapper(command: str) -> None:
    found = reach(command)
    assert found.named == ["src/suite"]
    assert found.collected == ["src/suite"]
    assert "src/suite/pyproject.toml" in protected(command)
    assert "src/pyproject.toml" in protected(command)
    assert "src/other/pyproject.toml" not in protected(command)


def test_a_file_and_an_id_name_their_directory_and_collect_nothing_else() -> None:
    for command in ("pytest src/suite/test_s.py", "pytest src/suite/test_s.py::test_s"):
        found = reach(command)
        assert found.files == ["src/suite/test_s.py"]
        assert found.named == ["src/suite"]
        assert found.collected == []
        assert not any("test_*.py" in p for p in protected(command))


def test_a_config_file_given_with_c_is_protected_literally_and_the_check_reads_the_root() -> None:
    for command in ("pytest -c ci/pytest.ini", "pytest --config-file=ci/pytest.ini"):
        assert "ci/pytest.ini" in protected(command)
        assert "**/test_*.py" in protected(command)
    assert "ci/pytest.ini" in protected(f"pytest -c {ROOT}/ci/pytest.ini src/suite")
    assert "src/suite/tox.ini" in protected("pytest -c ci/pytest.ini src/suite")


def test_a_path_outside_the_checkout_reads_the_root() -> None:
    assert reach("pytest /elsewhere/src/suite").named == [""]
    assert reach("pytest src/suite", root="").named == ["src/suite"]
    assert reach("pytest /abs/src/suite", root="").named == [""]


def test_a_second_pytest_in_a_shell_string_is_read_too() -> None:
    found = reach("sh -c 'pytest src/suite && pytest src/other/test_o.py'")
    assert found.named == ["src/suite", "src/other"]


def test_an_unknown_option_followed_by_a_value_reads_the_root_but_a_flag_does_not() -> None:
    assert reach("pytest --new-thing src/suite").named == ["src/suite", ""]
    assert reach("pytest --new-thing=1 src/suite").named == ["src/suite"]
    assert reach("pytest --new-thing").named == [""]


def test_a_root_level_test_protects_a_root_init_file() -> None:
    assert "__init__.py" in protected("pytest")
    assert "__init__.py" in protected("pytest test_root.py")
    assert "__init__.py" not in protected("pytest src/other")
    assert "src/suite/__init__.py" in protected("pytest src/suite")
    assert "src/suite/__init__.py" in protected("make test")


CONFIG = ["**/pyproject.toml", "**/tox.ini", "**/setup.cfg"]
STRICT = ["**/test_*.py", "**/*_test.py"]
KEEPS_THE_COVER = (
    "make -C src/suite test pytest",
    "sh -c 'pytest \"src/suite'",
    "xargs sh -c 'pytest src/suite $0'",
    "python -c 'import os; os.system(\"pytest src/suite\")'",
    "script 'pytest src/suite'",
    "bash -c 'pytest $(echo src/suite)'",
    "bash -c 'pytest `echo src/suite`'",
)
REPLACING = (
    "sh -c 'PYTEST_ADDOPTS=-c=x pytest src/suite'",
    "env PYTEST_ADDOPTS=--rootdir=x pytest src/suite",
    "sh -c 'PYTHONPATH=src pytest src/suite'",
    "env PYTHONPATH=src pytest src/suite",
    "bash -lc 'export PYTHONPATH=src; pytest src/suite'",
)


@pytest.mark.parametrize(
    "command",
    [
        "sh -c 'cd src/suite && pytest -q'",
        "sh -c 'pushd src && pytest'",
        "make -C src/suite test pytest",
        "pytest -C x",
        "uv run --directory src/suite pytest",
        "uv run --project src/suite pytest",
        "env -C src/suite pytest",
        "pytest --chdir=src/suite",
        "sh -c 'pytest \"src/suite'",
        "bash -c 'pytest $TARGET'",
        "bash -c 'pytest $(echo src/suite)'",
        "bash -c 'pytest `echo src/suite`'",
        "pytest $TARGET",
        "pytest -p myplugin src/suite",
        "pytest -pmyplugin src/suite",
        "pytest --pyargs pkg",
        "pytest -o python_files=check_*.py src/suite",
        "pytest -opython_files=check_*.py src/suite",
        "pytest --override-ini=testpaths=src src/suite",
        "pytest --override-ini python_functions=check_* src/suite",
        "pytest /elsewhere/src/suite",
        "pytest src/not_committed",
        "pytest --new-thing value src/suite",
        "pytest -o addopts=-q src/suite",
        "pytest -oaddopts=-q src/suite",
        "pytest --override-ini=addopts=-c=x src/suite",
        "pytest --override-ini addopts=-p=x src/suite",
        "uv run --directory src sh -c 'pytest src/suite'",
        "xargs sh -c 'pytest src/suite $0'",
        "python -c 'import os; os.system(\"pytest src/suite\")'",
        "script 'pytest src/suite'",
    ],
)
def test_a_shape_that_cannot_be_placed_protects_tests_and_conftest_at_any_depth(
    command: str,
) -> None:
    found = reach(command)
    assert found.unknown, command
    assert found.named[-1] == ""
    assert set(STRICT) <= set(protected(command)), command
    assert "**/conftest.py" in protected(command)
    covered = set(CONFIG) <= set(protected(command))
    assert covered == (command in KEEPS_THE_COVER), command
    argv = tuple(shlex.split(command))
    assert relaxable(argv) == (not covered), command
    if not covered:
        assert reading(argv) is not None, command


@pytest.mark.parametrize("command", REPLACING)
def test_an_argv_that_sets_a_variable_the_plugin_needs_is_refused(command: str) -> None:
    argv = tuple(shlex.split(command))
    assert overrides(argv)


@pytest.mark.parametrize("command", ["sh -c 'cd src && pytest'", "env FOO=1 pytest -q"])
def test_an_argv_that_sets_neither_variable_is_not_refused(command: str) -> None:
    assert not overrides(tuple(shlex.split(command)))


def test_the_cover_does_not_depend_on_the_evidence_mode_of_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = "sh -c 'cd src/suite && pytest -q'"
    for mode in ("off", "warn", "enforce"):
        monkeypatch.setenv("RELAY_EVIDENCE", mode)
        assert not set(CONFIG) <= set(protected(command))


@pytest.mark.parametrize(
    "command",
    [
        "sh -c 'tox -e py && pytest -q'",
        "sh -c 'cd src/suite && make test && pytest -q'",
        "sh -c 'env -i pytest && pytest'",
        "sh -c 'nox -s tests; pytest -q'",
        "sh -c './run.sh && pytest -q'",
        "sh -c 'cd src/suite && pytest -q > out.txt'",
    ],
)
def test_a_script_with_a_command_the_plugin_does_not_reach_keeps_the_cover(command: str) -> None:
    assert not relaxable(tuple(shlex.split(command)))
    found = reach(command)
    if found.unknown:
        assert set(CONFIG) <= set(protected(command)), command


@pytest.mark.parametrize(
    "command",
    [
        "pytest src/suite",
        "pytest -o cache_dir=x src/suite",
        "sh -lc 'pytest src/suite'",
        "env sh -c 'pytest src/suite'",
        "timeout 60 bash -c 'pytest src/suite'",
        "uv run sh -c 'pytest src/suite'",
        "nice -n 5 sh -ec 'pytest src/suite'",
        "env -i FOO=1 zsh -c 'pytest src/suite'",
        "sh -ec 'pytest src/suite'",
        "bash -xc 'pytest src/suite'",
        "sh -c 'pytest src/suite > out.txt'",
        "sh -c 'pytest src/suite 2>&1 | tee out.txt'",
        "sh -c 'pytest src/suite 2>/dev/null'",
        "sh -c 'pytest src/suite >> out.txt 2>&1'",
        "sh -c 'pytest < in.txt src/suite'",
        "pytest src/suite 2>/dev/null",
        "pytest src/suite > out.txt",
    ],
)
def test_a_readable_shape_does_not_widen_to_any_depth(command: str) -> None:
    found = reach(command)
    assert not found.unknown, command
    assert found.named == ["src/suite"], command
    assert "**/tox.ini" not in protected(command)


def test_the_strict_result_is_real_only_when_a_pytest_invocation_was_found() -> None:
    assert reach("pytest $X").real
    assert reach("sh -c 'cd x && make test'").unknown
    assert not reach("sh -c 'cd x && make test'").real
    assert not reach("make test").real
    assert reach("sh -c 'make test; pytest src/suite'").real


def test_doctest_modules_is_noted_and_protects_nothing_new() -> None:
    command = "pytest --doctest-modules src/suite"
    assert reach(command).doctest
    assert protected(command) == protected("pytest src/suite")
    assert not reach("pytest --doctest-glob=*.rst src/suite").doctest
    assert not reach("pytest src/suite").doctest


def test_a_whitespace_token_that_names_pytest_is_a_pytest_invocation_that_cannot_be_read() -> None:
    found = reach("script 'pytest src/suite'")
    assert found.real
    assert found.unknown
    assert set(STRICT) <= set(protected("script 'pytest src/suite'"))
    assert set(CONFIG) <= set(protected("script 'pytest src/suite'"))
    assert not reach("script 'make test'").real
