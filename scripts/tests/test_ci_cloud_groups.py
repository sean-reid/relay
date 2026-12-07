import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
TESTS = ROOT / "packages" / "cloud" / "tests"


def job() -> dict[str, Any]:
    found: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["cloud"]
    return found


def groups() -> dict[str, list[str]]:
    matrix = job()["strategy"]["matrix"]
    paths = {entry["group"]: entry["paths"].split() for entry in matrix["include"]}
    assert sorted(paths) == sorted(matrix["group"])
    return paths


def test_every_end_to_end_file_runs_in_exactly_one_cloud_group() -> None:
    marked = sorted(
        f"packages/cloud/tests/{path.name}"
        for path in TESTS.glob("test_*.py")
        if re.search(r"^pytestmark = pytest\.mark\.tofu$", path.read_text(), re.MULTILINE)
    )
    listed = sorted(path for paths in groups().values() for path in paths)
    assert listed == marked
    assert len(set(listed)) == len(listed)


def test_the_cloud_job_runs_the_files_of_its_group_and_nothing_else() -> None:
    commands = [step["run"] for step in job()["steps"] if "run" in step]
    assert "uv run pytest -q -rs --durations=10 -m tofu ${{ matrix.paths }}" in commands
