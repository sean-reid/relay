import re
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml
from shard_proof import collect_real, problems

import ci_shards

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
DOCKERFILE = ROOT / "images" / "lean" / "Dockerfile"
SLIM = "relay-lean-slim:ci"
NEEDS_MATHLIB = {
    "packages/controller/tests/test_environment_notes_docker.py": 1,
    "packages/controller/tests/test_evidence_lean_docker.py": 1,
    "packages/controller/tests/test_lean_attacks_names.py": 1,
    "packages/controller/tests/test_lean_docker.py": 7,
    "packages/controller/tests/test_lean_docker_candidates.py": 21,
    "packages/controller/tests/test_lean_docker_export.py": 2,
    "packages/controller/tests/test_lean_forged.py": 4,
    "packages/controller/tests/test_lean_honest.py": 2,
    "packages/controller/tests/test_lean_project_attacks.py": 2,
    "packages/controller/tests/test_lean_run.py": 2,
    "packages/worker/tests/test_script_lean.py": 3,
}


FULL = "relay-lean-mathlib:ci"


def lean_job(name: str = "lean") -> dict[str, Any]:
    job: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"][name]
    return job


def pytest_step(name: str = "lean") -> tuple[str, list[str]]:
    """The marker expression and the paths of a job's pytest command."""
    (run,) = [step["run"] for step in lean_job(name)["steps"] if "pytest" in step.get("run", "")]
    tokens = shlex.split(run.replace("${{ matrix.shard }}", "1/3"))
    for flag in ("--shard", "--shard-record"):
        if flag in tokens:
            del tokens[tokens.index(flag) : tokens.index(flag) + 2]
    marker = tokens[tokens.index("-m") + 1]
    after = tokens[tokens.index("pytest") + 1 :]
    paths = [t for t in after[after.index(marker) + 1 :] if not t.startswith("-")]
    assert all(t.startswith("packages/") for t in paths), paths
    return marker, paths


def collected(marker: str, paths: list[str]) -> set[str]:
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", marker, *paths],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode in (0, 5), done.stdout[-2000:] + done.stderr[-2000:]
    return {line for line in done.stdout.splitlines() if "::" in line}


def test_the_job_runs_every_lean_image_test_that_does_not_need_mathlib() -> None:
    marker, paths = pytest_step()
    assert marker == "lean_image and not lean_mathlib"
    everything = collected("lean_image", [])
    running = collected(marker, paths)
    needing = collected("lean_image and lean_mathlib", [])
    assert everything
    assert running
    assert everything == running | needing
    assert not running & needing


def test_the_tests_that_need_mathlib_are_the_ones_listed() -> None:
    needing = collected("lean_image and lean_mathlib", [])
    counts = Counter(node.split("::")[0] for node in needing)
    assert dict(counts) == {file: count for file, count in NEEDS_MATHLIB.items() if count}
    assert sum(NEEDS_MATHLIB.values()) == len(needing)
    for file in NEEDS_MATHLIB:
        assert (ROOT / file).exists(), file


def test_the_job_builds_the_small_image_and_fails_without_it() -> None:
    job = lean_job()
    env = job["env"]
    assert env["RELAY_LEAN_IMAGE_TESTS"] == "1"
    assert env["RELAY_REQUIRE_LEAN_IMAGE"] == "1"
    assert env["RELAY_LEAN_BASE_IMAGE"] == SLIM
    (build,) = [s["run"] for s in job["steps"] if "docker build" in s.get("run", "")]
    assert build == (
        f"docker build --build-arg LIBS=bare --build-arg RELAY_BASE_REGISTRY -t {SLIM} images/lean"
    )
    assert 0 < job["timeout-minutes"] <= 12


def test_the_mathlib_job_builds_the_production_image_and_runs_the_tests_that_need_it() -> None:
    marker, paths = pytest_step("lean-mathlib")
    assert marker == "lean_image and lean_mathlib"
    assert paths == []
    job = lean_job("lean-mathlib")
    assert job["if"] == lean_job()["if"]
    assert job["env"] == {**lean_job()["env"], "RELAY_LEAN_BASE_IMAGE": FULL}
    builds = [s["run"] for s in job["steps"] if "docker build" in s.get("run", "")]
    assert [
        line.strip() for run in builds for line in run.splitlines() if "docker build" in line
    ] == [f"docker build --build-arg RELAY_BASE_REGISTRY -t {FULL} images/lean"]
    assert job["runs-on"] == "ubuntu-24.04-arm"
    assert 0 < job["timeout-minutes"] <= 26
    runs = [step.get("run", "") for step in job["steps"]]
    built = next(i for i, run in enumerate(runs) if "docker build" in run)
    tested = next(i for i, run in enumerate(runs) if "pytest" in run)
    assert built < tested


def test_the_two_lean_jobs_together_run_every_lean_image_test() -> None:
    small = collected(pytest_step()[0], pytest_step()[1])
    full = collected(pytest_step("lean-mathlib")[0], [])
    assert small | full == collected("lean_image", [])
    assert not small & full


def shard_specs(name: str) -> list[str]:
    rows = lean_job(name)["strategy"]["matrix"]["include"]
    assert [row["shard"] for row in rows] == [f"{k}/{len(rows)}" for k in range(1, len(rows) + 1)]
    return [f"{name}:{row['shard']}" for row in rows]


@pytest.mark.parametrize("name", ["lean", "lean-mathlib"])
def test_each_lean_job_is_sharded_and_uploads_its_times(name: str) -> None:
    job = lean_job(name)
    assert job["name"] == f"{name} (${{{{ matrix.shard }}}})"
    assert job["strategy"]["fail-fast"] is False
    (run,) = [s["run"] for s in job["steps"] if "pytest" in s.get("run", "")]
    assert f"--shard {name}:${{{{ matrix.shard }}}} --shard-record timings.json" in run
    (upload,) = [s for s in job["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["name"] == f"timings-{name}-${{{{ strategy.job-index }}}}"
    assert upload["with"]["path"] == "timings.json"
    assert upload["if"] == "always()"


@pytest.mark.parametrize("name", ["lean", "lean-mathlib"])
def test_every_lean_test_is_in_exactly_one_shard(name: str) -> None:
    marker, paths = pytest_step(name)
    report = collect_real(["-m", marker, *paths], shard_specs(name))
    assert report["all"]
    assert problems(report) == {"dropped": [], "doubled": [], "empty": []}


@pytest.mark.parametrize("name", ["lean", "lean-mathlib"])
def test_the_timings_cover_every_file_and_the_shards_come_out_even(name: str) -> None:
    marker, paths = pytest_step(name)
    files = {n.split("::")[0] for n in collected(marker, paths)}
    seconds = ci_shards.load(name)
    assert files <= seconds.keys()
    loads = sorted(sum(seconds[f] for f in shard) for shard in ci_shards.split(files, seconds, 3))
    heaviest_file = max(seconds[f] for f in files)
    assert loads[-1] <= max(1.5 * loads[0], heaviest_file)


def stages() -> list[tuple[str, str, list[str]]]:
    """Each stage of the Dockerfile as its name, its base and its lines."""
    found: list[tuple[str, str, list[str]]] = []
    for line in DOCKERFILE.read_text("utf-8").splitlines():
        start = re.match(r"FROM (\S+)(?: AS (\S+))?$", line)
        if start:
            found.append((start.group(2) or "", start.group(1), []))
        elif found:
            found[-1][2].append(line)
    return found


def test_the_production_image_is_the_last_stage_and_takes_its_libraries_from_fetch() -> None:
    text = DOCKERFILE.read_text("utf-8")
    assert text.startswith("ARG LIBS=full\n")
    name, base, lines = stages()[-1]
    assert name == ""
    assert base.startswith("${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:")
    copied = re.findall(r"COPY --from=(\S+) ", "\n".join(lines))
    assert copied == ["fetch", "fetch", "fetch"]


def test_the_small_image_leaves_out_the_libraries_and_nothing_else_differs() -> None:
    by_name = {name: (base, lines) for name, base, lines in stages()}
    assert by_name["fetch"][0] == "${LIBS}"
    assert not any(line.strip() for line in by_name["fetch"][1])
    assert by_name["full"][0] == "export"
    assert by_name["bare"][0] == "export"
    assert not any("project" in line for line in by_name["bare"][1])
    assert any("lake exe cache get" in line for line in by_name["full"][1])
    assert not any("lake" in line for line in by_name["bare"][1])
    assert by_name["export"][0] == "toolchain"


def commands(lines: list[str]) -> list[str]:
    """The shell commands of a stage's RUN lines, continuations joined, split at `;` and `&&`."""
    runs = re.sub(r"\\\n", " ", "\n".join(lines))
    found: list[str] = []
    for run in re.findall(r"^RUN (.+)$", runs, re.MULTILINE):
        found += [part.strip() for part in re.split(r";|&&", run) if part.strip()]
    return found


def recursive_targets(command: str) -> list[str]:
    words = shlex.split(command)
    if words[:1] not in (["chmod"], ["chown"]) or not any(
        w == "--recursive" or (w.startswith("-") and "R" in w) for w in words
    ):
        return []
    return [w for w in words[1:] if w.startswith("/")]


def test_the_production_image_rewrites_no_big_tree_after_copying_it_in() -> None:
    _, _, lines = stages()[-1]
    targets = [t for c in commands(lines) for t in recursive_targets(c)]
    assert targets == ["/opt/relay-lean"]


def test_the_modes_under_opt_are_set_in_the_run_that_creates_the_files() -> None:
    by_name = {name: lines for name, _, lines in stages()}
    for stage, creates in (("toolchain", "tar --zstd"), ("full", "cp --parents")):
        (run,) = [r for r in re.split(r"\n(?=\S)", "\n".join(by_name[stage])) if creates in r]
        assert "go-w" in run


@pytest.mark.parametrize("pin", ["LEAN_VERSION", "LEAN_SHA256_X86_64", "LEAN_SHA256_AARCH64"])
def test_the_toolchain_pins_are_declared_once_for_both_images(pin: str) -> None:
    assert len(re.findall(rf"^ARG {pin}=", DOCKERFILE.read_text("utf-8"), re.MULTILINE)) == 1
