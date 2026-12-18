import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import ci_cloud_tests as runner
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
TESTS = ROOT / "packages" / "cloud" / "tests"
SIZES = (13, 14)


def jobs() -> dict[str, Any]:
    found: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]
    return found


def times() -> dict[str, Any]:
    found: dict[str, Any] = json.loads(runner.TIMES.read_text("utf-8"))
    return found


def rows(count: int) -> list[dict[str, str]]:
    return runner.matrix(count)["include"]


def files_of(row: dict[str, str]) -> list[str]:
    return sorted(re.split(r"[\s,]+", row["paths"]))


def marked() -> list[str]:
    return sorted(
        f"packages/cloud/tests/{path.name}"
        for path in TESTS.glob("test_*.py")
        if re.search(r"^pytestmark = pytest\.mark\.tofu$", path.read_text(), re.MULTILINE)
    )


def test_every_end_to_end_file_has_seconds_and_none_has_seconds_without_a_file() -> None:
    listed = sorted(f"packages/cloud/tests/{name}" for name in times()["pinned"]["seconds"])
    assert listed == marked()


@pytest.mark.parametrize("count", SIZES)
def test_every_end_to_end_file_runs_in_exactly_one_group_on_the_pinned_opentofu(
    count: int,
) -> None:
    pinned = [row for row in rows(count) if row["tofu"] == times()["pinned"]["tofu"]]
    assert len(pinned) == count
    listed = sorted(path for row in pinned for path in files_of(row))
    assert listed == marked()
    assert len(set(listed)) == len(listed)


@pytest.mark.parametrize("count", SIZES)
def test_a_newer_opentofu_runs_only_files_the_pinned_one_runs_and_none_twice(count: int) -> None:
    newer = [row for row in rows(count) if row["tofu"] != times()["pinned"]["tofu"]]
    assert [row["tofu"] for row in newer] == [times()["newer"]["tofu"]]
    listed = sorted(path for row in newer for path in files_of(row))
    assert listed == sorted(f"packages/cloud/tests/{n}" for n in times()["newer"]["seconds"])
    assert set(listed) <= set(marked())
    assert len(set(listed)) == len(listed)


@pytest.mark.parametrize("count", SIZES)
def test_files_that_share_a_process_stay_together(count: int) -> None:
    units = [unit for row in rows(count) for unit in row["paths"].split()]
    for names in times()["joined"]:
        joined = ",".join(f"packages/cloud/tests/{name}" for name in names)
        assert units.count(joined) == 1


@pytest.mark.parametrize("count", SIZES)
def test_the_unit_that_proves_the_build_is_in_one_group_and_names_are_unique(count: int) -> None:
    owners = [
        row["group"]
        for row in rows(count)
        if any(runner.OWNS_THE_BUILD in path for path in files_of(row))
    ]
    assert len(owners) == 1
    names = [(row["group"], row["tofu"]) for row in rows(count)]
    assert len(set(names)) == len(names)
    for row in rows(count):
        units = row["paths"].split()
        assert row["parallel"] == str(min(runner.SIDE_BY_SIDE, len(units)))


def test_the_groups_are_balanced_by_seconds() -> None:
    for count in SIZES:
        sums = [
            sum(runner.weight(unit) for unit in row["paths"].split())
            for row in rows(count)
            if row["tofu"] == times()["pinned"]["tofu"]
        ]
        assert max(sums) - min(sums) <= max(runner.SECONDS.values())


CONTENTION = 0.225


def slower(lanes: int) -> float:
    """A file's time on `lanes` at once, against its time on the pinned number of lanes.

    A file takes 1.9 times as long among five as alone, the 661 s against 350 s of
    test_old_addresses.py, so each added lane costs it about a fifth of its time alone."""
    return (1 + CONTENTION * (lanes - 1)) / (1 + CONTENTION * (runner.PINNED_SIDE_BY_SIDE - 1))


def finish(units: list[str]) -> float:
    """When a group ends if its longest units start first on `SIDE_BY_SIDE` lanes."""
    count = min(runner.SIDE_BY_SIDE, len(units))
    lanes = [0.0] * count
    for took in sorted((runner.weight(unit) for unit in units), reverse=True):
        lanes[lanes.index(min(lanes))] += took * slower(count)
    return max(lanes)


def test_the_lanes_never_cost_more_than_the_pinned_five_did() -> None:
    assert runner.SIDE_BY_SIDE < runner.PINNED_SIDE_BY_SIDE
    assert slower(runner.PINNED_SIDE_BY_SIDE) == 1
    assert slower(runner.SIDE_BY_SIDE) < 0.8


@pytest.mark.parametrize("count", SIZES)
def test_every_pinned_group_ends_before_the_deadline_with_room_to_spare(count: int) -> None:
    command = next(
        step["run"]
        for step in jobs()["cloud"]["steps"]
        if "ci_cloud_tests.py" in step.get("run", "")
    )
    deadline = int(re.search(r"--deadline (\d+)", command)[1])  # type: ignore[index]
    for row in rows(count):
        if row["tofu"] == times()["pinned"]["tofu"]:
            assert finish(row["paths"].split()) <= deadline - 20, row["group"]


def test_a_list_that_cannot_fill_the_groups_or_misses_a_joined_file_is_an_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="cannot fill"):
        runner.matrix(len(runner.SECONDS) + 1)
    broken = times()
    del broken["pinned"]["seconds"]["test_up_refusals.py"]
    path = tmp_path / "times.json"
    path.write_text(json.dumps(broken))
    with pytest.raises(ValueError, match=r"test_up_refusals\.py have no seconds"):
        runner.matrix(10, path)
    with pytest.raises(ValueError, match="share a process"):
        runner.merged({"test_up_changes.py": 1}, times()["joined"])


def test_seconds_for_a_file_that_is_not_there_are_an_error(tmp_path: Path) -> None:
    extra = times()
    extra["pinned"]["seconds"]["test_gone.py"] = 100
    path = tmp_path / "times.json"
    path.write_text(json.dumps(extra))
    with pytest.raises(ValueError, match=r"test_gone\.py in ci_times\.json are not"):
        runner.matrix(10, path)


def test_asking_for_a_matrix_prints_json_and_a_failure_prints_nothing() -> None:
    script = str(ROOT / "scripts" / "ci_cloud_tests.py")
    done = subprocess.run(
        [sys.executable, script, "--matrix", "14"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0
    assert json.loads(done.stdout) == runner.matrix(14)
    failed = subprocess.run(
        [sys.executable, script, "--matrix", "99"], capture_output=True, text=True, check=False
    )
    assert failed.returncode != 0
    assert failed.stdout == ""


def test_the_changes_job_picks_thirteen_cloud_jobs_for_a_heavy_change_and_fourteen_otherwise() -> (
    None
):
    steps = jobs()["changes"]["steps"]
    step = next(step for step in steps if step.get("id") == "matrix")
    assert step["env"] == {"HEAVY": "${{ steps.paths.outputs.heavy }}"}
    script = step["run"]
    assert "jobs=13" in script
    assert 'if [ "$HEAVY" != true ]; then jobs=14; fi' in script
    assert 'matrix="$(python3 scripts/ci_cloud_tests.py --matrix "$jobs")"' in script
    assert 'test -n "$matrix"' in script
    assert 'echo "cloud_matrix=$matrix" >> "$GITHUB_OUTPUT"' in script
    assert (
        jobs()["changes"]["outputs"]["cloud_matrix"] == "${{ steps.matrix.outputs.cloud_matrix }}"
    )
    assert len(runner.matrix(13)["include"]) == 14
    assert len(runner.matrix(14)["include"]) == 15


def test_the_cloud_job_takes_its_matrix_from_the_changes_job_and_runs_one_group() -> None:
    job = jobs()["cloud"]
    assert job["needs"] == "changes"
    assert job["strategy"]["matrix"] == "${{ fromJSON(needs.changes.outputs.cloud_matrix) }}"
    commands = [step["run"] for step in job["steps"] if "run" in step]
    assert (
        "python3 scripts/ci_cloud_tests.py --parallel ${{ matrix.parallel }} --deadline 780 --mirror ${{ matrix.paths }}"
        in commands
    )


def test_the_cloud_job_cannot_hang_for_hours() -> None:
    assert jobs()["cloud"]["timeout-minutes"] <= 15
