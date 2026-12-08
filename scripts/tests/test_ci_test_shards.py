from typing import Any

import pytest
import yaml
from shard_proof import ROOT, collect_real, problems

import ci_shards

WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
MARKER = "not docker and not tofu"
COMMAND = (
    f'uv run pytest -q -m "{MARKER}" --shard tests:${{{{ matrix.shard }}}} '
    "--shard-record timings.json"
)


def job() -> dict[str, Any]:
    found: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["tests"]
    return found


def specs() -> list[str]:
    return [f"tests:{row['shard']}" for row in job()["strategy"]["matrix"]["include"]]


@pytest.fixture(scope="module")
def report() -> dict[str, list[str]]:
    return collect_real(["-m", MARKER], specs())


def test_the_shards_are_numbered_one_to_n_of_n() -> None:
    shards = [row["shard"] for row in job()["strategy"]["matrix"]["include"]]
    count = len(shards)
    assert shards == [f"{k}/{count}" for k in range(1, count + 1)]


def test_each_shard_runs_one_command_that_names_no_path() -> None:
    runs = [step["run"] for step in job()["steps"] if "pytest" in step.get("run", "")]
    assert runs == [COMMAND]


def test_every_test_is_in_exactly_one_shard(report: dict[str, list[str]]) -> None:
    files = {nodeid.split("::")[0] for nodeid in report["all"]}
    assert len(report["all"]) >= len(files) > 0
    assert problems(report) == {"dropped": [], "doubled": [], "empty": []}


def test_every_file_check_ran_is_split_whole(report: dict[str, list[str]]) -> None:
    owner: dict[str, set[str]] = {}
    for spec, ids in report.items():
        for nodeid in ids if spec != "all" else []:
            owner.setdefault(nodeid.split("::")[0], set()).add(spec)
    assert {file for file, specs_ in owner.items() if len(specs_) != 1} == set()
    assert owner.keys() == {nodeid.split("::")[0] for nodeid in report["all"]}


def test_the_guard_sees_a_dropped_a_doubled_and_an_empty_shard() -> None:
    whole = ["a.py::one", "a.py::two", "b.py::one"]
    assert problems({"all": whole, "x": ["a.py::one", "a.py::two"], "y": ["b.py::one"]}) == {
        "dropped": [],
        "doubled": [],
        "empty": [],
    }
    lost = {"all": whole, "x": ["a.py::one"], "y": ["b.py::one"]}
    assert problems(lost)["dropped"] == ["a.py::two"]
    twice = {"all": whole, "x": [*whole], "y": ["b.py::one"]}
    assert problems(twice)["doubled"] == ["b.py::one"]
    assert problems({"all": whole, "x": whole, "y": []})["empty"] == ["y"]


def test_the_timings_cover_most_of_the_files(report: dict[str, list[str]]) -> None:
    files = {nodeid.split("::")[0] for nodeid in report["all"]}
    untimed = sorted(files - ci_shards.load("tests").keys())
    assert len(untimed) * 4 <= len(files), (
        f"{len(untimed)} of {len(files)} test files have no timing, so the shards are uneven. "
        "Download the timings-tests-* artifacts of a CI run and run "
        "python3 scripts/ci_shards.py merge tests timings-*.json"
    )
