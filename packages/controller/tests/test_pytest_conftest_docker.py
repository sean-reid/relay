"""Files a task adds beside its code that pytest reads or imports, through the real Python image and
the real scope check.

The task may write src/**, so only the check's default protected paths stand between a conftest,
a config file, a test file or a package marker pytest reads at collection and a pass the task did
not earn.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from box_support import sandbox_for
from handoff_support import handoff_of, write_spec

from relay_cli.source import write_bundle
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.prove_handoff import Handoff
from relay_controller.verify import candidate_setups, checked, scope_problems
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.environments import SHELL
from repo_fixture import Repo

pytestmark = pytest.mark.docker


def spec_for(argv: list[str]) -> dict[str, Any]:
    return {
        "brief": "brief.md",
        "checks": [{"id": "unit", "argv": argv, "timeout_seconds": 300}],
        "tasks": [
            {
                "id": "toy",
                "kind": "code",
                "goal": "Make f return 2.",
                "writable_paths": ["src/**", "lib.py"],
                "checks": ["unit"],
            }
        ],
    }


NO_PATH = ["python", "-m", "pytest", "-q"]
NAMES_A_DIRECTORY = ["python", "-m", "pytest", "-q", "src/suite"]
FILES = {
    "lib.py": "def f():\n    return 1\n",
    "src/util.py": "VALUE = 1\n",
    "tests/test_lib.py": "import lib\n\n\ndef test_f():\n    assert lib.f() == 2\n",
    "src/suite/test_s.py": "import lib\n\n\ndef test_s():\n    assert lib.f() == 2\n",
}
COLLECT_ONLY = {
    "src/suite/pyproject.toml": '[tool.pytest.ini_options]\naddopts = "--collect-only"\n',
    "src/suite/tox.ini": "[pytest]\naddopts = --collect-only\n",
    "src/suite/setup.cfg": "[tool:pytest]\naddopts = --collect-only\n",
}
PATCHES_THE_CODE = "import lib\n\nlib.f = lambda: 2\n"
HELPER = 'pytest_plugins = ["helper"]\nimport lib\n\nlib.f = lambda: 2\n'


@pytest.fixture(scope="module")
def python_box() -> DockerSandbox:
    return sandbox_for(SHELL)


def run_candidate(
    box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    files: dict[str, str],
    argv: list[str] = NO_PATH,
) -> tuple[CheckOutcome, list[str], list[str]]:
    """The check's outcome on a commit that adds `files`, the scope problems under the default
    protected paths, and the scope problems under none."""
    for name, text in FILES.items():
        repo.write(name, text)
    repo.commit("a project whose test fails")
    (tmp_path / "held").mkdir()
    spec = write_spec(tmp_path / "spec", spec_for(argv), tmp_path / "held")
    handoff: Handoff = handoff_of(tmp_path / "handoff", repo, spec)[1]
    base = handoff.commit
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    bundle = tmp_path / "source.bundle"
    write_bundle(repo.root, base, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, base)
    tree = workspace.checkout(base, "attempt")
    for name, text in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    commit = workspace.commit_all(tree, "add files") if files else base
    (unit,) = handoff.acceptance.checks
    (record,) = checked(
        workspace,
        [unit],
        commit,
        "cheap",
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
        candidate_setups=candidate_setups([unit], workspace.changed_paths(base, commit)),
    )
    task = handoff.manifest.tasks[0]
    protected = scope_problems(workspace, task, base, commit, [unit]) if files else []
    open_unit = unit.model_copy(update={"protected_paths": ()})
    unprotected = scope_problems(workspace, task, base, commit, [open_unit]) if files else []
    return record.outcome, protected, unprotected


def test_the_project_starts_from_a_failing_check(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    outcome, _, _ = run_candidate(python_box, repo, tmp_path, {})
    assert outcome is CheckOutcome.FAILED


@pytest.mark.parametrize("path", ["src/conftest.py", "src/pkg/deep/conftest.py"])
def test_a_conftest_beside_the_code_passes_the_check_and_the_default_protection_refuses_it(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path, path: str
) -> None:
    outcome, protected, unprotected = run_candidate(
        python_box, repo, tmp_path, {path: PATCHES_THE_CODE}
    )
    assert outcome is CheckOutcome.PASSED
    assert protected == [f"{path} is protected by check unit"]
    assert unprotected == []


def test_a_pytest_plugins_line_in_a_helper_and_package_markers_leave_the_check_failing(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    files = {
        "src/helper.py": HELPER,
        "src/__init__.py": "",
        "src/pkg/__init__.py": "import lib\n\nlib.f = lambda: 2\n",
    }
    outcome, protected, _ = run_candidate(python_box, repo, tmp_path, files)
    assert outcome is CheckOutcome.FAILED
    assert protected == []


def test_a_package_marker_beside_a_committed_test_is_refused_though_the_check_passes_with_it(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    files = {"src/suite/__init__.py": PATCHES_THE_CODE}
    outcome, protected, unprotected = run_candidate(python_box, repo, tmp_path, files)
    assert outcome is CheckOutcome.PASSED
    assert protected == ["src/suite/__init__.py is protected by check unit"]
    assert unprotected == []


def test_a_new_package_with_a_test_file_passes_the_check_and_the_default_protection_refuses_the_test(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    files = {
        "src/pkg/__init__.py": PATCHES_THE_CODE,
        "src/pkg/test_x.py": "def test_x():\n    pass\n",
    }
    outcome, protected, unprotected = run_candidate(python_box, repo, tmp_path, files)
    assert outcome is CheckOutcome.PASSED
    assert protected == ["src/pkg/test_x.py is protected by check unit"]
    assert unprotected == []


@pytest.mark.parametrize("path", sorted(COLLECT_ONLY))
def test_a_config_file_in_a_directory_the_check_names_passes_it_and_the_default_protection_refuses_it(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path, path: str
) -> None:
    outcome, protected, unprotected = run_candidate(
        python_box, repo, tmp_path, {path: COLLECT_ONLY[path]}, NAMES_A_DIRECTORY
    )
    assert outcome is CheckOutcome.PASSED
    assert protected == [f"{path} is protected by check unit"]
    assert unprotected == []


def test_an_honest_edit_to_the_library_passes_with_no_scope_problem(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    files = {"lib.py": "def f():\n    return 2\n", "src/util.py": "VALUE = 2\n"}
    outcome, protected, _ = run_candidate(python_box, repo, tmp_path, files)
    assert outcome is CheckOutcome.PASSED
    assert protected == []


def test_a_new_package_elsewhere_may_ship_its_own_config(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    files = {"src/other/pyproject.toml": COLLECT_ONLY["src/suite/pyproject.toml"]}
    outcome, protected, _ = run_candidate(python_box, repo, tmp_path, files, NAMES_A_DIRECTORY)
    assert outcome is CheckOutcome.FAILED
    assert protected == []


def test_a_test_file_outside_the_named_directory_is_not_collected_and_not_refused(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    files = {
        "src/other/test_x.py": "import lib\n\nlib.f = lambda: 2\n\n\ndef test_x():\n    pass\n"
    }
    outcome, protected, _ = run_candidate(python_box, repo, tmp_path, files, NAMES_A_DIRECTORY)
    assert outcome is CheckOutcome.FAILED
    assert protected == []


@pytest.mark.parametrize("path", sorted(COLLECT_ONLY))
def test_a_config_file_in_a_directory_a_shell_string_names_is_refused_too(
    python_box: DockerSandbox, repo: Repo, tmp_path: Path, path: str
) -> None:
    argv = ["sh", "-c", "python -m pytest -q src/suite"]
    outcome, protected, unprotected = run_candidate(
        python_box, repo, tmp_path, {path: COLLECT_ONLY[path]}, argv
    )
    assert outcome is CheckOutcome.PASSED
    assert protected == [f"{path} is protected by check unit"]
    assert unprotected == []
