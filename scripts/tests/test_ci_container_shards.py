from collections import Counter
from typing import Any

import pytest
import yaml
from shard_proof import ROOT, collect_real, problems

WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
RECORD = "--shard-record timings.json"
CAP = "packages/api/tests/test_cap.py::test_finalize_at_the_cap_finishes_inside_the_bound"
COMMAND = (
    f"uv run pytest -q -rs --durations=30 -m docker --deselect {CAP} "
    '$(for path in $IGNORE; do echo "--ignore=$path"; done) '
    "${{ matrix.split }} ${{ matrix.paths }}"
)


def container_job() -> dict[str, Any]:
    job: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["container"]
    return job


def entries() -> list[dict[str, str]]:
    include: list[dict[str, str]] = container_job()["strategy"]["matrix"]["include"]
    return include


def groups() -> dict[tuple[str, str], list[dict[str, str]]]:
    """The rows that run the same paths and ignores, which split one selection between them."""
    found: dict[tuple[str, str], list[dict[str, str]]] = {}
    for entry in entries():
        found.setdefault((entry.get("paths", ""), entry.get("ignore", "")), []).append(entry)
    return found


def args_of(paths: str, ignore: str) -> list[str]:
    return [
        "-m",
        "docker",
        "--deselect",
        CAP,
        *(f"--ignore={p}" for p in ignore.split()),
        *paths.split(),
    ]


def spec_of(row: dict[str, str]) -> str:
    """`sandbox:2/6` from `--shard sandbox:2/6 --shard-record timings.json`, or "" for no split."""
    if not row["split"]:
        return ""
    assert row["split"].startswith("--shard ")
    assert row["split"].endswith(f" {RECORD}")
    return row["split"].removeprefix("--shard ").removesuffix(f" {RECORD}")


@pytest.fixture(scope="module")
def whole() -> list[str]:
    return collect_real(["-m", "docker"], [])["all"]


def test_every_path_exists() -> None:
    for entry in entries():
        for path in [*entry.get("paths", "").split(), *entry.get("ignore", "").split()]:
            assert (ROOT / path).exists(), path


def test_the_shards_of_a_split_are_numbered_one_to_n_of_n() -> None:
    for rows in groups().values():
        specs = [spec for spec in map(spec_of, rows) if spec]
        if not specs:
            assert len(rows) == 1
            continue
        assert len(specs) == len(rows)
        (name,) = {spec.split(":")[0] for spec in specs}
        count = len(specs)
        assert sorted(spec.split(":")[1] for spec in specs) == sorted(
            f"{k}/{count}" for k in range(1, count + 1)
        )
        assert [row["shard"] for row in rows] == [f"{name} {spec.split(':')[1]}" for spec in specs]


def test_each_shard_runs_one_command_and_the_cap_test_runs_alone_in_one() -> None:
    steps = [step for step in container_job()["steps"] if "pytest" in step.get("run", "")]
    main = next(step for step in steps if "-m docker" in step["run"])
    cap = [step for step in steps if step["run"].rstrip().endswith(CAP)]
    assert main["run"] == COMMAND
    assert main["env"] == {
        "IGNORE": "${{ matrix.ignore }}",
        "RELAY_REAL_REGISTRY": "${{ matrix.registry }}",
        "RELAY_PLAYWRIGHT_CACHE": "/home/runner/.cache/relay-playwright",
    }
    assert len(cap) == 1
    assert cap[0]["if"] == "matrix.cap == 'yes'"
    assert len([entry for entry in entries() if entry.get("cap") == "yes"]) == 1
    (upload,) = [s for s in container_job()["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["name"] == "timings-sandbox-${{ strategy.job-index }}"
    assert upload["with"]["path"] == "timings.json"


def test_every_docker_test_runs_in_exactly_one_shard(whole: list[str]) -> None:
    assert whole
    ran: Counter[str] = Counter()
    for (paths, ignore), rows in groups().items():
        specs = [spec for spec in map(spec_of, rows) if spec]
        args = args_of(paths, ignore)
        report = collect_real(args, specs)
        if specs:
            assert problems(report) == {"dropped": [], "doubled": [], "empty": []}
        ran.update(report["all"])
    ran.update([CAP])
    assert sorted(ran.elements()) == sorted(whole)
