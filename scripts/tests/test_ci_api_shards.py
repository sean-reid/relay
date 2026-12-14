import shlex
from typing import Any

import pytest
import yaml
from shard_proof import ROOT, collect_real, problems

WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
CAP = "packages/api/tests/test_cap.py::test_finalize_at_the_cap_finishes_inside_the_bound"
HEAD = (
    "uv run pytest -q -rs --shard api:${{ matrix.shard }} --shard-record timings.json "
    f"--deselect {CAP} "
)
PATHS = [
    "packages/api",
    "packages/cli/tests/test_remote.py",
    "packages/cli/tests/test_remote_client.py",
    "packages/cli/tests/test_remote_interrupt.py",
    "packages/cli/tests/test_remote_control.py",
    "packages/cli/tests/test_remote_questions.py",
    "packages/cli/tests/test_hints.py",
    "packages/store/tests/test_presign.py",
    "packages/store/tests/test_unavailable.py",
    "packages/store/tests/test_availability.py",
    "packages/store/tests/test_s3.py",
    "packages/cli/tests/test_notes.py",
    "packages/cli/tests/test_prepare_notes.py",
]
PACKAGING = (
    "scripts/package-api.sh",
    "uv run pytest -q scripts/tests/test_package_api.py",
    "uv run pytest -q scripts/tests/test_package_notify.py",
    "scripts/package-broker.sh",
)


def job() -> dict[str, Any]:
    found: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["api"]
    return found


def rows() -> list[dict[str, str]]:
    include: list[dict[str, str]] = job()["strategy"]["matrix"]["include"]
    return include


def main_run() -> str:
    (run,) = [s["run"] for s in job()["steps"] if "--shard" in s.get("run", "")]
    assert isinstance(run, str)
    return run


def specs() -> list[str]:
    return [f"api:{row['shard']}" for row in rows()]


@pytest.fixture(scope="module")
def report() -> dict[str, list[str]]:
    paths = shlex.split(main_run().removeprefix(HEAD))
    return collect_real(["--deselect", CAP, *paths], specs())


def test_the_shards_are_numbered_one_to_n_of_n() -> None:
    count = len(rows())
    assert [row["shard"] for row in rows()] == [f"{k}/{count}" for k in range(1, count + 1)]


def test_each_shard_runs_one_command_over_the_same_paths() -> None:
    assert main_run().startswith(HEAD)
    assert shlex.split(main_run().removeprefix(HEAD)) == PATHS


def test_the_packaging_steps_run_in_exactly_one_shard() -> None:
    assert len([row for row in rows() if row.get("package") == "yes"]) == 1
    steps = [s for s in job()["steps"] if s.get("run", "").strip() in PACKAGING]
    assert [s["run"].strip() for s in steps] == list(PACKAGING)
    assert {s["if"] for s in steps} == {"matrix.package == 'yes'"}


def test_every_shard_uploads_its_times() -> None:
    (upload,) = [s for s in job()["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["name"] == "timings-api-${{ strategy.job-index }}"
    assert upload["with"]["path"] == "timings.json"


def test_every_test_of_the_selection_is_in_exactly_one_shard(
    report: dict[str, list[str]],
) -> None:
    assert report["all"]
    assert problems(report) == {"dropped": [], "doubled": [], "empty": []}
