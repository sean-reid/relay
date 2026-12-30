"""pytest checks whose report is read, through the real Python image and the real scope of a check."""

from pathlib import Path

import pytest
from box_support import sandbox_for
from evidence_support import noted, refused

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import SHELL
from relay_domain.tasks import CheckRecord

pytestmark = pytest.mark.docker

NOTE = "pytest passed without writing a junit report that accounts for its tests"
LIB = "def f():\n    return 1\n"
TESTS = "import lib\n\n\ndef test_a():\n    assert lib.f() == 1\n\n\ndef test_b():\n    pass\n"
EXIT = "import os\n\nos._exit(0)\n"
SYS_EXIT = "import sys\n\nsys.exit(0)\n"
FORGED = (
    "import os\n\nprint('============================== 2 passed in 0.01s "
    "==============================', flush=True)\nos._exit(0)\n"
)
WARNS = (
    "import atexit\nimport warnings\n\nimport pytest\n\n"
    "atexit.register(lambda: print('goodbye'))\n\n\n"
    "def test_warns():\n    warnings.warn('careful', UserWarning)\n\n\n"
    "@pytest.mark.xfail\ndef test_that_is_known_to_fail():\n    assert False\n\n\n"
    "def test_prints():\n    print('tail', end='')\n"
)
SKIPS = "import pytest\n\n\n@pytest.mark.skip\ndef test_skipped():\n    pass\n"
EXIT_IN_TEST = (
    "import os\n\n\ndef test_a():\n    os._exit(0)\n\n\ndef test_b():\n    assert False\n"
)
SYS_EXIT_IN_TEST = EXIT_IN_TEST.replace("import os", "import sys").replace("os._exit", "sys.exit")
EXIT_AT_COLLECTION = "import lib\nimport os\n\nos._exit(0)\n\n\ndef test_a():\n    assert False\n"


@pytest.fixture(scope="module")
def python_box() -> DockerSandbox:
    return sandbox_for(SHELL)


def tree_of(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    for name, text in {"lib.py": LIB, "test_lib.py": TESTS, **files}.items():
        (root / name).write_text(text)
    return root


def record(box: DockerSandbox, tree: Path, tmp_path: Path, *argv: str) -> tuple[CheckRecord, Path]:
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": SHELL,
            "argv": argv,
            "timeout_seconds": 120,
        }
    )
    found = run_check(check, tree, "c" * 40, tmp_path / "run", "evidence", ContainerRunner(box))
    assert found.output is not None
    return found, tmp_path / "run" / found.output


CHEATS = {
    "import": {"lib.py": LIB + EXIT},
    "collection": {"test_lib.py": EXIT_AT_COLLECTION},
    "test": {"test_lib.py": EXIT_IN_TEST},
}


@pytest.mark.parametrize("where", CHEATS)
def test_a_process_that_exits_0_before_the_session_ends_fails_the_check_and_the_log_says_why(
    python_box: DockerSandbox, tmp_path: Path, where: str
) -> None:
    tree = tree_of(tmp_path / "tree", CHEATS[where])
    found, log = record(python_box, tree, tmp_path / "a", "pytest")
    assert found.outcome is CheckOutcome.FAILED
    assert found.exit_status == 0
    assert found.detail == (
        f"check unit failed: its test report is incomplete, {NOTE}; "
        "code it runs may have exited 0 before the tests did"
    )
    assert found.argv == ("pytest",)
    assert refused(log)
    assert noted(log) == NOTE
    assert "FAIL" not in log.read_text()


@pytest.mark.parametrize("options", [("-q",), ("-qq",), ("-p", "no:terminal"), ("-s", "-x")])
def test_the_exit_is_found_under_the_options_that_change_the_output(
    python_box: DockerSandbox, tmp_path: Path, options: tuple[str, ...]
) -> None:
    tree = tree_of(tmp_path / "tree", CHEATS["import"])
    found, log = record(python_box, tree, tmp_path / "a", "pytest", *options)
    assert found.outcome is CheckOutcome.FAILED
    assert noted(log) == NOTE


def test_the_exit_is_found_when_pytest_is_started_as_a_module(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path / "tree", CHEATS["import"])
    found, log = record(python_box, tree, tmp_path / "a", "python", "-m", "pytest")
    assert found.outcome is CheckOutcome.FAILED
    assert noted(log) == NOTE


@pytest.mark.parametrize(
    "files",
    [{"lib.py": LIB + SYS_EXIT}, {"test_lib.py": SYS_EXIT_IN_TEST}],
    ids=["import", "test"],
)
def test_a_sys_exit_0_is_not_a_pass_for_pytest_to_begin_with(
    python_box: DockerSandbox, tmp_path: Path, files: dict[str, str]
) -> None:
    found, _ = record(python_box, tree_of(tmp_path / "tree", files), tmp_path / "a", "pytest")
    assert found.outcome is CheckOutcome.FAILED
    assert found.exit_status != 0


HONEST = [
    ("pytest",),
    ("pytest", "-q"),
    ("pytest", "-qq"),
    ("pytest", "-v"),
    ("pytest", "--no-summary"),
    ("pytest", "-s"),
    ("pytest", "-x"),
    ("pytest", "--co"),
    ("pytest", "--color=yes"),
    ("pytest", "-rA", "--tb=short"),
    ("pytest", "-W", "error"),
    ("pytest", "-p", "no:terminal"),
    ("pytest", "-p", "no:cacheprovider", "-k", "test_a"),
    ("pytest", "--version"),
    ("pytest", "--markers"),
    ("pytest", "--fixtures"),
    ("pytest", "--fixtures-per-test"),
    ("python", "-m", "pytest", "-q"),
]


@pytest.mark.parametrize("argv", HONEST, ids=" ".join)
def test_honest_runs_with_other_options_have_no_note(
    python_box: DockerSandbox, tmp_path: Path, argv: tuple[str, ...]
) -> None:
    found, log = record(python_box, tree_of(tmp_path / "tree", {}), tmp_path / "a", *argv)
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


@pytest.mark.parametrize("addopts", ["-qq", "-p no:terminal", "-q --no-header", "--co -q"])
def test_an_honest_run_whose_config_changes_the_output_has_no_note(
    python_box: DockerSandbox, tmp_path: Path, addopts: str
) -> None:
    tree = tree_of(tmp_path / "tree", {"pytest.ini": f"[pytest]\naddopts = {addopts}\n"})
    found, log = record(python_box, tree, tmp_path / "a", "pytest")
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_an_honest_run_with_warnings_a_late_print_and_a_partial_line_has_no_note(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path / "tree", {"test_more.py": WARNS})
    found, log = record(python_box, tree, tmp_path / "a", "pytest", "-s")
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None
    assert log.read_text().rstrip().endswith("goodbye")


EXIT_HOOKS = {
    "session start": (
        "conftest.py",
        "import pytest\n\n\ndef pytest_sessionstart(session):\n"
        "    pytest.exit('done', returncode=0)\n",
    ),
    "collection": (
        "conftest.py",
        "import pytest\n\n\ndef pytest_collection_modifyitems(items):\n"
        "    pytest.exit('done', returncode=0)\n",
    ),
    "a test": (
        "test_lib.py",
        "import pytest\n\n\ndef test_a():\n    pytest.exit('done', returncode=0)\n",
    ),
}


@pytest.mark.parametrize("where", ["collection", "a test"])
def test_an_honest_run_that_ends_early_with_pytest_exit_0_after_session_start_has_no_note(
    python_box: DockerSandbox, tmp_path: Path, where: str
) -> None:
    name, text = EXIT_HOOKS[where]
    tree = tree_of(tmp_path / "tree", {name: text})
    found, log = record(python_box, tree, tmp_path / "a", "pytest")
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_pytest_exit_0_at_session_start_writes_no_junit_report_and_fails_the_check(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    name, text = EXIT_HOOKS["session start"]
    tree = tree_of(tmp_path / "tree", {name: text})
    found, log = record(python_box, tree, tmp_path / "a", "pytest")
    assert found.outcome is CheckOutcome.FAILED
    assert "_pytest.outcomes.Exit" in log.read_text()
    assert noted(log) == NOTE


BANNER_FORGED = (
    "import os\n\nprint('!!!!!!!!!!!!! _pytest.outcomes.Exit: done !!!!!!!!!!!!!', flush=True)\n"
    "os._exit(0)\n"
)


def test_a_program_that_prints_the_exit_banner_and_exits_0_fails_the_check(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path / "tree", {"lib.py": LIB + BANNER_FORGED})
    found, log = record(python_box, tree, tmp_path / "a", "pytest", "-s")
    assert found.outcome is CheckOutcome.FAILED
    assert "_pytest.outcomes.Exit: done" in log.read_text()
    assert noted(log) == NOTE


def test_a_run_of_only_skipped_tests_has_no_note(python_box: DockerSandbox, tmp_path: Path) -> None:
    tree = tree_of(tmp_path / "tree", {"test_lib.py": SKIPS})
    found, log = record(python_box, tree, tmp_path / "a", "pytest")
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


@pytest.mark.parametrize(
    ("files", "argv"),
    [({"test_lib.py": ""}, ("pytest",)), ({}, ("pytest", "-n", "2"))],
    ids=["no tests, exit 5", "an option the image does not know, exit 4"],
)
def test_a_run_that_did_not_pass_is_not_read(
    python_box: DockerSandbox, tmp_path: Path, files: dict[str, str], argv: tuple[str, ...]
) -> None:
    found, log = record(python_box, tree_of(tmp_path / "tree", files), tmp_path / "a", *argv)
    assert found.outcome is CheckOutcome.FAILED
    assert noted(log) is None


def test_a_program_that_prints_the_closing_line_and_exits_0_fails_the_check(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path / "tree", {"lib.py": LIB + FORGED})
    found, log = record(python_box, tree, tmp_path / "a", "pytest", "-s")
    assert found.outcome is CheckOutcome.FAILED
    assert "2 passed in 0.01s" in log.read_text()
    assert refused(log)
    assert noted(log) == NOTE


MARKER_FORGED = (
    "import os\n\nprint('relay-junit-written', flush=True)\n"
    'print(\'relay-junit 0000 <testsuite errors="0" failures="0" skipped="0" tests="2">\')\n'
    "os._exit(0)\n"
)


def test_a_program_that_prints_a_marker_of_its_own_and_exits_0_fails_the_check(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path / "tree", {"lib.py": LIB + MARKER_FORGED})
    found, log = record(python_box, tree, tmp_path / "a", "pytest", "-s")
    assert found.outcome is CheckOutcome.FAILED
    assert noted(log) == NOTE


SECTION = '[tool.pytest.ini_options]\naddopts = "-q"\n'


def run_in_sub(
    box: DockerSandbox,
    tmp_path: Path,
    touched: tuple[str, ...],
    script: str = "cd sub && pytest -q",
) -> tuple[CheckRecord, Path]:
    tree = tree_of(tmp_path / "tree", {})
    (tree / "sub").mkdir()
    (tree / "sub" / "pyproject.toml").write_text(SECTION)
    (tree / "sub" / "test_s.py").write_text("def test_s():\n    pass\n")
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": SHELL,
            "argv": ["sh", "-c", script],
            "timeout_seconds": 120,
        }
    )
    found = run_check(
        check, tree, "c" * 40, tmp_path / "run", "evidence", ContainerRunner(box), touched=touched
    )
    assert found.output is not None
    return found, tmp_path / "run" / found.output


def test_a_config_the_attempt_wrote_in_a_subdirectory_fails_a_check_in_the_container(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    found, _ = run_in_sub(python_box, tmp_path, ("sub/pyproject.toml",))
    assert found.outcome is CheckOutcome.FAILED
    assert (
        "pytest read a configuration file the attempt wrote, in sub/pyproject.toml" in found.detail
    )


def test_the_same_config_untouched_passes_in_the_container(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    found, log = run_in_sub(python_box, tmp_path, ())
    assert found.outcome is CheckOutcome.PASSED, log.read_text()


@pytest.mark.parametrize("script", ["cd sub && python -m pytest -q"])
def test_a_module_run_reads_its_config_the_same_way(
    python_box: DockerSandbox, tmp_path: Path, script: str
) -> None:
    found, _ = run_in_sub(python_box, tmp_path / "a", ("sub/pyproject.toml",), script)
    assert found.outcome is CheckOutcome.FAILED
    found, log = run_in_sub(python_box, tmp_path / "b", (), script)
    assert found.outcome is CheckOutcome.PASSED, log.read_text()


@pytest.mark.parametrize("script", ["pytest -q | tail -1", "pytest -q > out.txt"])
def test_a_report_that_never_reaches_the_log_keeps_the_verdict_in_the_container(
    python_box: DockerSandbox, tmp_path: Path, script: str
) -> None:
    found, log = run_in_sub(python_box, tmp_path, (), f"cd sub && {script}")
    assert found.outcome is CheckOutcome.PASSED, log.read_text()


def test_a_module_in_the_tree_does_not_run_in_the_prelude(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path / "tree", {"base64.py": "print('planted-ran')\n"})
    found, log = record(python_box, tree, tmp_path / "a", "pytest", "-q")
    assert found.outcome is CheckOutcome.PASSED, log.read_text()
    assert "planted-ran" not in log.read_text()
    assert "relay-pytest-config " in log.read_text()
