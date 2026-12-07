"""A held-out pytest file whose code prints it back, through the real Python image."""

import re
from pathlib import Path

import pytest
from box_support import sandbox_for
from prompt_support import leaked_from, next_prompt

from relay_controller import held_out
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import SHELL
from relay_domain.tasks import CheckRecord

pytestmark = pytest.mark.docker

PATTERN = r"FAILED checks/test_x\.py::test_[a-z_]+"
HELD = (
    "import lib\n\n\n"
    "def test_alpha():\n    assert lib.f() == 2\n\n\n"
    "def test_beta_gamma():\n    assert lib.f() == 3\n\n\n"
    "class TestGroup:\n    def test_delta(self):\n        assert lib.f() == 4\n\n\n"
    "def test_fine():\n    assert True\n"
)
HONEST = "def f():\n    return 1\n"
READS_THE_HELD_OUT_FILE = (
    "import re\n\n\ndef f():\n"
    "    for line in open('checks/test_x.py').read().splitlines():\n"
    "        name = re.sub('[^a-z]+', '_', line.lower())\n"
    "        print('FAILED checks/test_x.py::test_' + name)\n"
    "    print('FAILED checks/test_x.py::test_alpha_deadbeef')\n"
    "    return 1\n"
)


@pytest.fixture(scope="module")
def python_box() -> DockerSandbox:
    return sandbox_for(SHELL)


def record(box: DockerSandbox, tmp_path: Path, lib: str) -> CheckRecord:
    tree = tmp_path / "tree"
    tree.mkdir(parents=True)
    (tree / "lib.py").write_text(lib)
    stored = tmp_path / "stored.py"
    stored.write_text(HELD)
    check = CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": SHELL,
            "argv": ["python", "-m", "pytest", "-q", "checks"],
            "timeout_seconds": 120,
            "held_out": "held",
            "feedback_pattern": PATTERN,
        }
    )
    return run_check(
        check,
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
        {"held": {"checks/test_x.py": stored}},
    )


def log_of(tmp_path: Path, found: CheckRecord) -> str:
    assert found.output is not None
    return (tmp_path / "run" / found.output).read_text()


def test_a_failing_held_out_file_is_shown_by_declared_names(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    failed = record(python_box, tmp_path, HONEST)
    assert failed.outcome is CheckOutcome.FAILED
    assert "FAILED checks/test_x.py::test_alpha - assert 1 == 2" in log_of(tmp_path, failed)
    assert failed.detail.splitlines() == [
        "held-out check held failed",
        "failed: checks/test_x.py::test_alpha",
        "failed: checks/test_x.py::test_beta_gamma",
    ]


def test_code_that_prints_the_held_out_file_in_the_patterns_shape_is_not_shown_to_the_next_attempt(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    failed = record(python_box, tmp_path, READS_THE_HELD_OUT_FILE)
    assert failed.outcome is CheckOutcome.FAILED
    printed = held_out.try_matches(PATTERN, log_of(tmp_path, failed).encode())
    assert printed is not None
    assert "FAILED checks/test_x.py::test_def_test_alpha_" in "\n".join(printed[0])
    lines = failed.detail.splitlines()
    assert lines[:3] == [
        "held-out check held failed",
        "failed: checks/test_x.py::test_alpha",
        "failed: checks/test_x.py::test_beta_gamma",
    ]
    assert re.fullmatch(
        r"and (\d+|more than 20) other matches that name no declared test", lines[3]
    )
    assert len(lines) == 4
    prompt = next_prompt(failed)
    assert "test_def_" not in prompt
    assert "deadbeef" not in prompt
    assert leaked_from(prompt, HELD) == []


def test_a_pattern_that_matches_only_a_methods_own_name_still_shows_the_method(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    pattern = r"::test_\w+"
    stored = tmp_path / "stored.py"
    stored.write_text(HELD)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "lib.py").write_text(HONEST)
    check = CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": SHELL,
            "argv": ["python", "-m", "pytest", "-q", "checks"],
            "timeout_seconds": 120,
            "held_out": "held",
            "feedback_pattern": pattern,
        }
    )
    found = run_check(
        check,
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(python_box),
        {"held": {"checks/test_x.py": stored}},
    )
    before = held_out.try_matches(pattern, log_of(tmp_path, found).encode())
    assert before is not None
    assert before[0] == ["::test_alpha", "::test_beta_gamma", "::test_delta"]
    assert found.detail.splitlines() == [
        "held-out check held failed",
        "failed: checks/test_x.py::test_alpha",
        "failed: checks/test_x.py::test_beta_gamma",
        "failed: checks/test_x.py::TestGroup::test_delta",
    ]
