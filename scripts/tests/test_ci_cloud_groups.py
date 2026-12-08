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


def entries() -> list[dict[str, str]]:
    found: list[dict[str, str]] = job()["strategy"]["matrix"]["include"]
    return found


PINNED = "1.12.4"


def pinned() -> str:
    versions = {entry["tofu"] for entry in entries()}
    assert PINNED in versions
    return PINNED


def files(version: str) -> list[str]:
    return sorted(
        path
        for entry in entries()
        if entry["tofu"] == version
        for path in re.split(r"[\s,]+", entry["paths"])
    )


def test_every_end_to_end_file_runs_in_exactly_one_group_on_the_pinned_opentofu() -> None:
    marked = sorted(
        f"packages/cloud/tests/{path.name}"
        for path in TESTS.glob("test_*.py")
        if re.search(r"^pytestmark = pytest\.mark\.tofu$", path.read_text(), re.MULTILINE)
    )
    listed = files(pinned())
    assert listed == marked
    assert len(set(listed)) == len(listed)


def test_a_newer_opentofu_runs_only_files_the_pinned_one_runs_and_none_twice() -> None:
    newer = set(files(pinned()))
    for version in {entry["tofu"] for entry in entries()} - {pinned()}:
        older = files(version)
        assert set(older) <= newer
        assert len(set(older)) == len(older)


def test_a_group_name_is_used_once_for_each_opentofu() -> None:
    names = [(entry["group"], entry["tofu"]) for entry in entries()]
    assert len(set(names)) == len(names)


def test_the_cloud_job_runs_the_files_of_its_group_and_nothing_else() -> None:
    commands = [step["run"] for step in job()["steps"] if "run" in step]
    assert (
        "python3 scripts/ci_cloud_tests.py --parallel ${{ matrix.parallel }} --deadline 780 ${{ matrix.paths }}"
        in commands
    )


def test_the_cloud_job_cannot_hang_for_hours() -> None:
    assert job()["timeout-minutes"] <= 12
