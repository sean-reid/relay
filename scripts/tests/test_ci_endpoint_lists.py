import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
SUPPORT = ROOT / "scripts" / "tests" / "support"

Step = tuple[list[str], list[str]]


@pytest.fixture(scope="module")
def collected(tmp_path_factory: pytest.TempPathFactory) -> list[dict[str, Any]]:
    report = tmp_path_factory.mktemp("report") / "report.json"
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "fixture_report"],
        cwd=ROOT,
        env={**os.environ, "FIXTURE_REPORT": str(report), "PYTHONPATH": str(SUPPORT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    rows: list[dict[str, Any]] = json.loads(report.read_text("utf-8"))
    return rows


def pytest_steps(variable: str) -> list[Step]:
    """For each step that runs pytest with the variable set: the paths it names and ignores."""
    workflow: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))
    found: list[Step] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if variable not in {**job.get("env", {}), **step.get("env", {})}:
                continue
            words = shlex.split(step.get("run", "").replace("$(", " ").replace(")", " "))
            if words[:3] != ["uv", "run", "pytest"]:
                continue
            ignores = [w.split("=", 1)[1] for w in words if w.startswith("--ignore=")]
            paths = [w.split("::")[0] for w in words[3:] if (ROOT / w.split("::")[0]).exists()]
            found.append((paths, ignores))
    return found


def listed(file: str, steps: list[Step]) -> bool:
    within = {file, *(str(parent) for parent in Path(file).parents)}
    return any(within & set(paths) and not within & set(ignores) for paths, ignores in steps)


@pytest.mark.parametrize(
    ("variable", "fixture", "docker_runs_elsewhere"),
    [
        ("RELAY_DYNAMODB_ENDPOINT", "dynamodb_endpoint", False),
        ("RELAY_S3_ENDPOINT", "s3_endpoint", True),
    ],
)
def test_every_test_file_that_needs_an_endpoint_is_in_a_step_that_sets_it(
    variable: str, fixture: str, docker_runs_elsewhere: bool, collected: list[dict[str, Any]]
) -> None:
    steps = pytest_steps(variable)
    assert steps
    needing = sorted(
        {
            row["file"]
            for row in collected
            if fixture in row["fixtures"] and not (docker_runs_elsewhere and row["docker"])
        }
    )
    assert needing
    assert [file for file in needing if not listed(file, steps)] == []


def test_listed_follows_directories_and_ignores() -> None:
    steps: list[Step] = [
        (["packages/store/tests/test_a.py", "packages/api"], ["packages/api/x.py"])
    ]
    assert listed("packages/store/tests/test_a.py", steps)
    assert listed("packages/api/tests/test_b.py", steps)
    assert not listed("packages/api/x.py", steps)
    assert not listed("packages/store/tests/test_b.py", steps)
