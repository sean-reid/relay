import shlex

import pytest

from relay_cli.init_files import default_protected
from relay_cli.init_pytest import VALUE_OPTIONS, PytestReach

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
        "sh -c 'cd x && pytest -q'",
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


@pytest.mark.parametrize("option", sorted(o for o in VALUE_OPTIONS if o.startswith("--")))
def test_every_value_taking_option_hides_its_value_in_both_forms(option: str) -> None:
    for command in (f"pytest {option} src/suite", f"pytest {option}=src/suite"):
        found = reach(command)
        assert found.named == [""], command
        assert found.collected == [""], command


@pytest.mark.parametrize("option", sorted(o for o in VALUE_OPTIONS if not o.startswith("--")))
def test_every_short_value_taking_option_hides_its_value(option: str) -> None:
    assert reach(f"pytest {option} src/suite").named == [""]
    assert reach(f"pytest {option}src/suite").named == [""]


def test_a_named_directory_is_read_beside_options_and_their_values() -> None:
    found = reach("pytest -q -k src -m unit --cov src --ignore tests/slow src/suite -p plugin")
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
