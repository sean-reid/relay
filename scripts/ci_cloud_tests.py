"""Runs the units of one cloud job as separate pytest processes, a few at a time.

    python3 scripts/ci_cloud_tests.py [--parallel N] UNIT...

A unit is a file, or files joined by commas that share one pytest process, because they share
the install a process makes once.

These tests spend most of their time waiting inside the AWS provider, so a runner with spare cores
finishes the job sooner with its files side by side. Each file is a pytest process of its own, with
its own stand-in server, home directory and OpenTofu plugin cache; the packages are built once.
Files start longest first. The output of each is printed whole when it ends, and the exit code is
nonzero if any process failed. Nothing here changes a plain `pytest` run.
"""

import argparse
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNS_THE_BUILD = "test_up_install.py"
SECONDS = {
    "test_up_recovery.py": 520,
    "test_up_republish.py": 340,
    "test_up_install.py": 330,
    "test_up_worker.py": 280,
    "test_up_cut_short.py": 220,
    "test_up_halfway.py": 230,
    "test_up_apply_failures.py": 200,
    "test_platform_plan.py": 200,
    "test_up_worker_boot.py": 200,
    "test_up_github_app.py": 210,
    "test_up_upgrade.py": 170,
    "test_up_signals.py": 255,
    "test_up_whole.py": 140,
    "test_up_whole_function.py": 140,
}
Running = tuple[str, "subprocess.Popen[bytes]", Path, float]
Starter = Callable[[str, dict[str, str], Path], "subprocess.Popen[bytes]"]


def weight(unit: str) -> int:
    return sum(SECONDS.get(Path(path).name, 100) for path in unit.split(","))


def longest_first(units: Sequence[str]) -> list[str]:
    return sorted(units, key=lambda unit: -weight(unit))


def pytest_command(unit: str) -> list[str]:
    return ["uv", "run", "pytest", "-q", "-rs", "--durations=15", "-m", "tofu", *unit.split(",")]


def start(path: str, env: dict[str, str], output: Path) -> "subprocess.Popen[bytes]":
    with output.open("wb") as handle:
        return subprocess.Popen(
            pytest_command(path), cwd=ROOT, env=env, stdout=handle, stderr=subprocess.STDOUT
        )


def prebuild() -> None:
    """The packages, made the way the command makes them, before any process reuses them."""
    code = (
        "import os; from relay_cloud import build, checkout; from relay_cloud.aws import without_aws;"
        "root, env = checkout.find(), without_aws(os.environ);"
        "build.package_api(root, env); build.package_broker(root, env); build.build_dashboard(root, env)"
    )
    subprocess.run(["uv", "run", "python", "-c", code], cwd=ROOT, check=True)


def run(
    units: Sequence[str],
    parallel: int,
    starter: Starter = start,
    build: Callable[[], None] = prebuild,
    poll: float = 0.5,
) -> int:
    """Runs the units, longest first, `parallel` at a time, and returns 1 if any failed.

    The file that proves the command's own build starts first and makes the packages; the others
    wait until its build is done and then reuse them. Without that file the packages are built
    here before anything starts."""
    ordered = longest_first(units)
    owner = next(
        (u for u in ordered if OWNS_THE_BUILD in map(os.path.basename, u.split(","))), None
    )
    folder = Path(tempfile.mkdtemp())
    flag = folder / "built"
    if owner is None:
        build()
        flag.touch()
    else:
        ordered.remove(owner)
        ordered.insert(0, owner)
    running: list[Running] = []
    failed = False
    index = 0
    while index < len(ordered) or running:
        built = flag.exists() or not any(item[0] == owner for item in running)
        while index < len(ordered) and len(running) < parallel and (index == 0 or built):
            path = ordered[index]
            env = {**os.environ, "RELAY_TEST_PLUGINS": f"plugins-{index}"}
            if path == owner:
                env["RELAY_TEST_BUILT_FLAG"] = str(flag)
            else:
                env["RELAY_TEST_SHARED_BUILD"] = "1"
            output = folder / f"{index}.out"
            running.append((path, starter(path, env, output), output, time.monotonic()))
            index += 1
            built = flag.exists() or not any(item[0] == owner for item in running)
        time.sleep(poll)
        for item in list(running):
            path, process, output, began = item
            if process.poll() is None:
                continue
            print(f"::group::{path} ({time.monotonic() - began:.0f} s, exit {process.returncode})")
            print(output.read_text(errors="replace"))
            print("::endgroup::", flush=True)
            failed = failed or process.returncode != 0
            running.remove(item)
    return 1 if failed else 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("units", nargs="+")
    arguments = parser.parse_args(argv)
    return run(arguments.units, arguments.parallel)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
