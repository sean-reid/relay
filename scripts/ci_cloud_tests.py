"""Runs the units of one cloud job as separate pytest processes, a few at a time.

    python3 scripts/ci_cloud_tests.py [--parallel N] [--deadline SECONDS] [--mirror] UNIT...
    python3 scripts/ci_cloud_tests.py --matrix GROUPS

A unit is a file, or files joined by commas that share one pytest process, because they share
the install a process makes once.

These tests spend most of their time waiting inside the AWS provider, so a runner with spare cores
finishes the job sooner with its files side by side. Each file is a pytest process of its own, with
its own stand-in server, home directory and OpenTofu plugin cache; the packages are built once.
Files start longest first. The output of each is printed whole when it ends, and the exit code is
nonzero if any process failed. Nothing here changes a plain `pytest` run.

--matrix prints the job matrix as JSON: the units of packages/cloud/ci_times.json packed into
GROUPS jobs, the longest first into the lightest, and the newer OpenTofu's own units as one more. The pins are seconds with
PINNED_SIDE_BY_SIDE files at once. Every run ends by printing each file's seconds, passing or not.
An end-to-end file with no seconds there, or a list that cannot fill GROUPS jobs, is an error.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import ci_provider_mirror as provider_mirror

ROOT = Path(__file__).resolve().parents[1]
OWNS_THE_BUILD = "test_up_install.py"
TIMES = ROOT / "packages" / "cloud" / "ci_times.json"
TESTS = "packages/cloud/tests"
SIDE_BY_SIDE = 3
SECONDS: dict[str, int] = json.loads(TIMES.read_text("utf-8"))["pinned"]["seconds"]
PINNED_SIDE_BY_SIDE: int = json.loads(TIMES.read_text("utf-8"))["pinned"]["lanes"]
REGISTRY: frozenset[str] = frozenset(json.loads(TIMES.read_text("utf-8"))["registry"])
MIRROR_VARIABLE = "RELAY_TEST_PROVIDER_MIRROR"
Running = tuple[str, "subprocess.Popen[bytes]", Path, float]
Starter = Callable[[str, dict[str, str], Path], "subprocess.Popen[bytes]"]


def weight(unit: str) -> int:
    return sum(SECONDS.get(Path(path).name, 100) for path in unit.split(","))


def longest_first(units: Sequence[str]) -> list[str]:
    return sorted(units, key=lambda unit: -weight(unit))


def registry_unit(unit: str) -> bool:
    """Whether a unit installs providers from the registry, the way an owner does."""
    return any(os.path.basename(path) in REGISTRY for path in unit.split(","))


def pytest_command(unit: str) -> list[str]:
    return ["uv", "run", "pytest", "-q", "-rs", "--durations=15", "-m", "tofu", *unit.split(",")]


def start(path: str, env: dict[str, str], output: Path) -> "subprocess.Popen[bytes]":
    with output.open("wb") as handle:
        return subprocess.Popen(
            pytest_command(path),
            cwd=ROOT,
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def prebuild() -> None:
    """The packages, made the way the command makes them, before any process reuses them."""
    code = (
        "import os; from relay_cloud import build, checkout; from relay_cloud.aws import without_aws;"
        "root, env = checkout.find(), without_aws(os.environ);"
        "build.package_api(root, env); build.package_broker(root, env); build.build_dashboard(root, env)"
    )
    subprocess.run(["uv", "run", "python", "-c", code], cwd=ROOT, check=True)


def end(process: "subprocess.Popen[bytes]") -> None:
    """Ends a process and the processes in its group."""
    if process.poll() is not None:
        return
    for sign in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sign)
        except (ProcessLookupError, PermissionError):
            process.send_signal(sign)
        try:
            process.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            continue


def show(
    path: str, process: "subprocess.Popen[bytes]", output: Path, began: float, note: str
) -> float:
    """A passing file's output is folded away; a failing file's is printed in the open.

    Returns the seconds the file took."""
    code = process.returncode
    took = time.monotonic() - began
    text = output.read_text(errors="replace")
    heading = f"{path} ({took:.0f} s, exit {code}{note})"
    if code == 0:
        print(f"::group::{heading}\n{text}\n::endgroup::", flush=True)
    else:
        print(f"{heading}\n{text}\n", flush=True)
    return took


def timings(took: Sequence[tuple[str, float, int]], whole: float) -> str:
    """One line a file, longest first, then the whole run, for reading how a run went."""
    lines = [
        f"timing {seconds:.0f} s exit {code} {path}"
        for path, seconds, code in sorted(took, key=lambda item: -item[1])
    ]
    return "\n".join([*lines, f"timing {whole:.0f} s whole run"])


def run(
    units: Sequence[str],
    parallel: int,
    starter: Starter = start,
    build: Callable[[], None] = prebuild,
    poll: float = 0.5,
    deadline: float = 600.0,
    mirror: Callable[[Path], Path] | None = None,
) -> int:
    """Runs the units, longest first, `parallel` at a time, and returns 1 if any failed.

    The unit with the file that proves the command's own build starts first and makes the
    packages; the others wait until its build is done and then reuse them. If that unit ends
    without saying the build is done, nothing more starts and the run fails. Without that unit
    the packages are built here before anything starts. A process still running when the
    deadline passes, or when this one is interrupted or ends for any reason, is ended, and what
    it has written so far is printed.

    With `mirror`, it is called first to fill a directory with the providers, and every unit but
    the ones in REGISTRY gets that directory in RELAY_TEST_PROVIDER_MIRROR, so its init installs
    from there; if the mirror cannot be made, nothing runs and the run fails."""
    if parallel < 1:
        raise ValueError("--parallel must be at least 1")
    ordered = longest_first(units)
    owner = next(
        (u for u in ordered if OWNS_THE_BUILD in map(os.path.basename, u.split(","))), None
    )
    folder = Path(tempfile.mkdtemp())
    flag = folder / "built"
    mirrored: Path | None = None
    if mirror is not None:
        try:
            mirrored = mirror(folder / "providers")
        except Exception as error:
            print(f"no provider mirror, so nothing runs: {error}")
            return 1
    if owner is None:
        build()
        flag.touch()
    else:
        ordered.remove(owner)
        ordered.insert(0, owner)
    running: list[Running] = []
    took: list[tuple[str, float, int]] = []
    failed = False
    index = 0
    started = time.monotonic()
    stop = started + deadline
    previous = {
        number: signal.signal(number, _interrupted) for number in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        while index < len(ordered) or running:
            owner_gone = (
                owner is not None
                and index > 0
                and not flag.exists()
                and not any(item[0] == owner for item in running)
            )
            if owner_gone and index < len(ordered):
                print(f"{owner} ended without finishing the build, so nothing more starts")
                failed = True
                index = len(ordered)
            built = flag.exists() or not any(item[0] == owner for item in running)
            while index < len(ordered) and len(running) < parallel and (index == 0 or built):
                path = ordered[index]
                env = {**os.environ, "RELAY_TEST_PLUGINS": f"plugins-{index}"}
                if mirrored is not None and not registry_unit(path):
                    env[MIRROR_VARIABLE] = str(mirrored)
                if path == owner:
                    env["RELAY_TEST_BUILT_FLAG"] = str(flag)
                else:
                    env["RELAY_TEST_SHARED_BUILD"] = "1"
                output = folder / f"{index}.out"
                running.append((path, starter(path, env, output), output, time.monotonic()))
                index += 1
                built = flag.exists() or not any(item[0] == owner for item in running)
            time.sleep(poll)
            late = time.monotonic() > stop
            for item in list(running):
                path, process, output, began = item
                if process.poll() is None and not late:
                    continue
                note = ""
                if process.poll() is None:
                    end(process)
                    note = f", ended at the deadline of {deadline:.0f} s"
                seconds = show(path, process, output, began, note)
                took.append((path, seconds, process.returncode))
                failed = failed or process.returncode != 0
                running.remove(item)
            if late and index < len(ordered):
                print("the deadline passed, so the files not yet started are not run")
                failed = True
                index = len(ordered)
    finally:
        for path, process, output, began in running:
            end(process)
            seconds = show(path, process, output, began, ", ended with the run")
            took.append((path, seconds, process.returncode))
        print(timings(took, time.monotonic() - started), flush=True)
        for number, handler in previous.items():
            signal.signal(number, handler)
        if mirrored is not None:
            provider_mirror.unseal(mirrored)
            shutil.rmtree(mirrored, ignore_errors=True)
    return 1 if failed else 0


def _interrupted(number: int, frame: object) -> None:
    raise SystemExit(128 + number)


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def merged(seconds: dict[str, int], joined: Sequence[Sequence[str]]) -> list[tuple[str, int]]:
    """The units of a list of files with their seconds: files that share a process are one unit."""
    left = dict(seconds)
    found: list[tuple[str, int]] = []
    for names in joined:
        if not set(names) <= set(left):
            if set(names) & set(left):
                raise ValueError(f"{', '.join(names)} share a process, so all need seconds")
            continue
        path = ",".join(f"{TESTS}/{name}" for name in names)
        found.append((path, sum(left.pop(name) for name in names)))
    found.extend((f"{TESTS}/{name}", took) for name, took in left.items())
    return found


def pack(units: Sequence[tuple[str, int]], count: int) -> list[list[str]]:
    """`count` groups, each unit going to the lightest group so far, the longest first."""
    if count < 1 or count > len(units):
        raise ValueError(f"{len(units)} units cannot fill {count} jobs")
    loads = [0] * count
    groups: list[list[str]] = [[] for _ in range(count)]
    for unit, took in sorted(units, key=lambda item: (-item[1], item[0])):
        lightest = min(range(count), key=lambda i: (loads[i], i))
        loads[lightest] += took
        groups[lightest].append(unit)
    return groups


def row(group: str, tofu: str, units: Sequence[str]) -> dict[str, str]:
    return {
        "group": group,
        "tofu": tofu,
        "parallel": str(min(SIDE_BY_SIDE, len(units))),
        "paths": " ".join(longest_first(units)),
    }


def marked_files(tests: Path = ROOT / TESTS) -> set[str]:
    """The names of the end-to-end files in the cloud tests folder."""
    return {
        path.name
        for path in tests.glob("test_*.py")
        if re.search(r"^pytestmark = pytest\.mark\.tofu$", path.read_text("utf-8"), re.MULTILINE)
    }


def check_listed(seconds: dict[str, int]) -> None:
    """Every end-to-end file needs seconds, and every entry needs a file."""
    found = marked_files()
    if missing := sorted(found - seconds.keys()):
        raise ValueError(f"{', '.join(missing)} have no seconds in {TIMES.name}")
    if extra := sorted(seconds.keys() - found):
        raise ValueError(f"{', '.join(extra)} in {TIMES.name} are not end-to-end test files")


def matrix(count: int, times: Path = TIMES) -> dict[str, list[dict[str, str]]]:
    """The cloud job's matrix: `count` jobs on the pinned OpenTofu, one on the newer."""
    data = json.loads(times.read_text("utf-8"))
    check_listed(data["pinned"]["seconds"])
    pinned = pack(merged(data["pinned"]["seconds"], data["joined"]), count)
    rows = [
        row(f"{number} of {count}", data["pinned"]["tofu"], group)
        for number, group in enumerate(pinned, start=1)
    ]
    (newer,) = pack(merged(data["newer"]["seconds"], data["joined"]), 1)
    rows.append(row("opentofu", data["newer"]["tofu"], newer))
    return {"include": rows}


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parallel", type=positive, default=3)
    parser.add_argument("--deadline", type=float, default=600.0, help="seconds before the run ends")
    parser.add_argument(
        "--mirror",
        action="store_true",
        help="install providers from one mirror made before the units start",
    )
    parser.add_argument("--matrix", type=positive, help="print the job matrix for this many jobs")
    parser.add_argument("units", nargs="*")
    arguments = parser.parse_args(argv)
    if arguments.matrix:
        print(json.dumps(matrix(arguments.matrix), separators=(",", ":")))
        return 0
    if not arguments.units:
        parser.error("name the units to run, or ask for --matrix")
    return run(
        arguments.units,
        arguments.parallel,
        deadline=arguments.deadline,
        mirror=provider_mirror.build if arguments.mirror else None,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
