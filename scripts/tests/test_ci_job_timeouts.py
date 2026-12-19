from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[2] / ".github" / "workflows").glob("*.y*ml"))


def jobs() -> list[tuple[str, str, dict[str, Any]]]:
    found = []
    for path in WORKFLOWS:
        for name, job in yaml.safe_load(path.read_text("utf-8"))["jobs"].items():
            found.append((path.name, name, job))
    return found


def test_there_are_workflows_to_check() -> None:
    assert {"ci.yml", "release-please.yml"} <= {path.name for path in WORKFLOWS}


@pytest.mark.parametrize(("path", "name", "job"), jobs())
def test_every_job_has_a_timeout(path: str, name: str, job: dict[str, Any]) -> None:
    if "uses" in job:
        return
    assert isinstance(job.get("timeout-minutes"), int), f"{path}: job {name} has no timeout-minutes"
