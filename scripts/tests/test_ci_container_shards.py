import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
CAP = "packages/api/tests/test_cap.py::test_finalize_at_the_cap_finishes_inside_the_bound"


def container_job() -> dict[str, Any]:
    job: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["container"]
    return job


def entries() -> list[dict[str, str]]:
    include: list[dict[str, str]] = container_job()["strategy"]["matrix"]["include"]
    return include


def shards() -> dict[str, list[str]]:
    return {entry["shard"]: entry["paths"].split() for entry in entries()}


def ignores() -> dict[str, list[str]]:
    return {entry["shard"]: entry.get("ignore", "").split() for entry in entries()}


def docker_files() -> set[str]:
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", "docker"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    return {line.split("::")[0] for line in done.stdout.splitlines() if "::" in line}


def covering(file: str) -> list[str]:
    within = {file, *(str(parent) for parent in Path(file).parents)}
    skipped = ignores()
    return [
        name
        for name, paths in shards().items()
        if within & set(paths) and not within & set(skipped[name])
    ]


def test_every_shard_path_exists() -> None:
    for paths in [*shards().values(), *ignores().values()]:
        for path in paths:
            assert (ROOT / path).exists(), path


def test_every_docker_test_file_is_in_exactly_one_shard() -> None:
    files = docker_files()
    assert files
    assert {file: covering(file) for file in files if len(covering(file)) != 1} == {}


def test_the_cap_test_runs_alone_in_the_shard_that_holds_its_file() -> None:
    steps = container_job()["steps"]
    pytest_steps = [step for step in steps if "pytest" in step.get("run", "")]
    main = next(step for step in pytest_steps if "-m docker" in step["run"])
    cap = [step for step in pytest_steps if step["run"].rstrip().endswith(CAP)]
    assert f"--deselect {CAP}" in main["run"]
    assert "--durations=30" in main["run"]
    assert main["run"].rstrip().endswith("${{ matrix.paths }}")
    assert main["env"] == {"IGNORE": "${{ matrix.ignore }}"}
    assert 'for path in $IGNORE; do echo "--ignore=$path"; done' in main["run"]
    assert len(cap) == 1
    (holder,) = covering(CAP.split("::")[0])
    assert cap[0]["if"] == f"matrix.shard == '{holder}'"
