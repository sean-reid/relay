from pathlib import Path

import pytest
from expected_support import listed

from relay_controller.expected_pytest import names_in
from relay_domain.environments import SHELL

PYTEST = ("python3", "-m", "pytest")


def test_module_functions_and_test_class_methods_are_listed() -> None:
    source = (
        "def test_a(): pass\n"
        "def testb(): pass\n"
        "def helper(): pass\n"
        "class TestC:\n"
        "    def test_d(self): pass\n"
        "    def check(self): pass\n"
        "    class TestInner:\n"
        "        def test_e(self): pass\n"
        "class Helper:\n"
        "    def test_f(self): pass\n"
    )
    assert names_in(source) == ["test_a", "testb", "TestC::test_d", "TestC::TestInner::test_e"]


@pytest.mark.parametrize(
    "source",
    [
        "import pytest\n@pytest.mark.skip\ndef test_a(): pass",
        "import pytest\n@pytest.mark.skip(reason='x')\ndef test_a(): pass",
        "import pytest\n@pytest.mark.skipif(True, reason='x')\ndef test_a(): pass",
        "import pytest\n@pytest.mark.xfail\ndef test_a(): pass",
        "import pytest\n@pytest.mark.slow\ndef test_a(): pass",
        "import pytest\n@pytest.fixture\ndef test_a(): pass",
        "import unittest\n@unittest.skip('x')\ndef test_a(): pass",
        "async def test_a(): pass",
        "def test_a():\n    yield 1",
        "import pytest\n@pytest.mark.parametrize('x', [])\ndef test_a(x): pass",
        "import pytest\n@pytest.mark.parametrize('x', params)\ndef test_a(x): pass",
        "import pytest\n@pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.skip)])\ndef test_a(x): pass",
        "import unittest\nclass TestA(unittest.TestCase):\n    def test_a(self): pass",
        "class TestA(Base):\n    def test_a(self): pass",
        "class TestA:\n    def __init__(self): pass\n    def test_a(self): pass",
        "class TestA:\n    __test__ = False\n    def test_a(self): pass",
        "import pytest\nclass TestA:\n    pytestmark = pytest.mark.skip\n    def test_a(self): pass",
        "import pytest\n@pytest.mark.skip\nclass TestA:\n    def test_a(self): pass",
        "import pytest\nclass TestA:\n    @pytest.mark.skip\n    def test_a(self): pass",
        "if True:\n    def test_a(): pass",
        "def test_a(): pass\ntest_a.__test__ = False",
        "__test__ = False\ndef test_a(): pass",
        "def test_a(:\n",
    ],
)
def test_what_pytest_would_skip_or_may_not_run_is_left_out(source: str) -> None:
    assert names_in(source + "\n") == []


def test_a_parametrized_test_is_listed_once_by_its_base_name() -> None:
    source = (
        "import pytest\n"
        "@pytest.mark.parametrize('x', [1, 2])\n"
        "def test_a(x): pass\n"
        "@pytest.mark.usefixtures('tmp_path')\n"
        "def test_b(): pass\n"
    )
    assert names_in(source) == ["test_a", "test_b"]


@pytest.mark.parametrize(
    "header",
    [
        "import pytest\npytestmark = pytest.mark.skip\n",
        "import pytest\npytestmark = [pytest.mark.skipif(True, reason='x')]\n",
        "import pytest\npytestmark = pytest.mark.xfail\n",
        "import pytest\npytestmark = pytest.mark.integration\n",
        "import pytest\nnp = pytest.importorskip('numpy')\n",
        "import pytest\npytest.importorskip('numpy')\n",
        "import pytest\npytest.skip('no', allow_module_level=True)\n",
        "import pytest, sys\nif sys.platform == 'win32':\n    pytest.skip('no', allow_module_level=True)\n",
    ],
)
def test_a_module_level_skip_or_import_guard_leaves_the_module_out(header: str) -> None:
    assert names_in(header + "def test_a(): pass\n") == []


def test_a_harmless_module_mark_keeps_the_tests() -> None:
    source = "import pytest\npytestmark = pytest.mark.usefixtures('x')\ndef test_a(): pass\n"
    assert names_in(source) == ["test_a"]


def test_comments_and_strings_with_test_text_give_no_names() -> None:
    source = (
        "# def test_commented(): pass\n"
        '"""\ndef test_in_docstring(): pass\n"""\n'
        'S = "def test_in_string(): pass"\n'
        "def test_real(): pass\n"
    )
    assert names_in(source) == ["test_real"]


def test_a_file_that_does_not_parse_gives_no_names() -> None:
    assert names_in("def test_a(:\n") == []
    assert names_in("def test_a():\n    pass\n\x00") == []


def tree(**extra: str) -> dict[str, str]:
    return {"tests/test_one.py": "def test_a(): pass\ndef test_b(): pass\n", **extra}


def test_default_file_names_are_collected(tmp_path: Path) -> None:
    files = tree(
        **{
            "tests/two_test.py": "def test_c(): pass\n",
            "tests/helper.py": "def test_d(): pass\n",
            "tests/conftest.py": "def test_e(): pass\n",
            "node_modules/x/test_x.py": "def test_f(): pass\n",
            ".hidden/test_h.py": "def test_g(): pass\n",
            "build/test_b.py": "def test_i(): pass\n",
        }
    )
    assert listed(tmp_path, files, PYTEST, SHELL) == [
        "tests/test_one.py::test_a",
        "tests/test_one.py::test_b",
        "tests/two_test.py::test_c",
    ]


def test_only_trusted_files_are_read(tmp_path: Path) -> None:
    files = tree(**{"tests/test_two.py": "def test_c(): pass\n"})
    assert listed(tmp_path / "a", files, PYTEST, SHELL, protected=("tests/test_two.py",)) == [
        "tests/test_two.py::test_c"
    ]
    assert listed(
        tmp_path / "b", files, PYTEST, SHELL, protected=(), landed=("tests/test_one.py",)
    ) == [
        "tests/test_one.py::test_a",
        "tests/test_one.py::test_b",
    ]
    assert listed(tmp_path / "c", files, PYTEST, SHELL, protected=()) == []


def test_path_arguments_narrow_the_list(tmp_path: Path) -> None:
    files = tree(
        **{
            "tests/test_two.py": "class TestK:\n    def test_m(self): pass\n    def test_n(self): pass\n",
            "other/test_three.py": "def test_z(): pass\n",
        }
    )
    run = (*PYTEST, "-q", "--tb=short", "-rA")
    assert listed(tmp_path / "1", files, (*run, "tests/test_one.py"), SHELL) == [
        "tests/test_one.py::test_a",
        "tests/test_one.py::test_b",
    ]
    assert listed(tmp_path / "2", files, (*run, "other"), SHELL) == ["other/test_three.py::test_z"]
    assert listed(tmp_path / "3", files, (*run, "tests/test_one.py::test_b"), SHELL) == [
        "tests/test_one.py::test_b"
    ]
    assert listed(tmp_path / "4", files, (*run, "tests/test_two.py::TestK"), SHELL) == [
        "tests/test_two.py::TestK::test_m",
        "tests/test_two.py::TestK::test_n",
    ]
    assert listed(tmp_path / "5", files, (*run, "tests/test_two.py::TestK::test_n"), SHELL) == [
        "tests/test_two.py::TestK::test_n"
    ]
    assert listed(tmp_path / "6", files, (*run, "tests/test_one.py", "other"), SHELL) == [
        "other/test_three.py::test_z",
        "tests/test_one.py::test_a",
        "tests/test_one.py::test_b",
    ]


def test_a_file_named_in_full_is_collected_under_any_name(tmp_path: Path) -> None:
    files = {"checks.py": "def test_a(): pass\n"}
    assert listed(tmp_path, files, (*PYTEST, "checks.py"), SHELL) == ["checks.py::test_a"]


@pytest.mark.parametrize(
    "arguments",
    [
        ("-k", "a"),
        ("-ka",),
        ("-k=a",),
        ("-m", "slow"),
        ("-xm", "slow"),
        ("--deselect", "tests/test_one.py::test_a"),
        ("--ignore=tests"),
        ("--ignore-glob=*"),
        ("--lf",),
        ("--last-failed",),
        ("--collect-only",),
        ("--co",),
        ("--pyargs", "pkg"),
        ("-p", "randomly"),
        ("-prandomly",),
        ("-c", "other.ini"),
        ("-o", "python_files=*.py"),
        ("--doctest-modules",),
        ("missing/path",),
        ("../escape",),
        ("--tb", "short"),
    ],
)
def test_arguments_that_select_by_anything_else_give_no_list(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    assert listed(tmp_path, tree(), (*PYTEST, *arguments), SHELL) is None


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pytest.ini", "[pytest]\npython_files = check_*.py\n"),
        ("pytest.ini", "[pytest]\naddopts = -m 'not slow'\n"),
        ("setup.cfg", "[tool:pytest]\npython_functions = check_*\n"),
        ("tox.ini", "[pytest]\nnorecursedirs = tests\n"),
        ("pyproject.toml", '[tool.pytest.ini_options]\npython_classes = ["Check*"]\n'),
        ("pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["other"]\n'),
        ("tests/conftest.py", "def pytest_collection_modifyitems(items):\n    items.clear()\n"),
        ("conftest.py", "def pytest_ignore_collect(collection_path):\n    return True\n"),
    ],
)
def test_a_config_or_a_collection_hook_that_changes_what_is_collected_gives_no_list(
    tmp_path: Path, name: str, text: str
) -> None:
    assert listed(tmp_path, tree(**{name: text}), PYTEST, SHELL) is None


def test_testpaths_does_not_matter_when_a_path_is_given(tmp_path: Path) -> None:
    files = tree(**{"pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["other"]\n'})
    assert listed(tmp_path, files, (*PYTEST, "tests"), SHELL) == [
        "tests/test_one.py::test_a",
        "tests/test_one.py::test_b",
    ]


def test_turning_a_plugin_off_does_not_narrow_the_list(tmp_path: Path) -> None:
    arguments = ("-p", "no:cacheprovider", "-pno:randomly", "-q")
    assert listed(tmp_path, tree(), (*PYTEST, *arguments), SHELL) == [
        "tests/test_one.py::test_a",
        "tests/test_one.py::test_b",
    ]
