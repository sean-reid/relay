"""Runs the units of one cloud job as separate pytest processes, a few at a time.

    python3 scripts/ci_cloud_tests.py [--parallel N] [--deadline SECONDS] UNIT...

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
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNS_THE_BUILD = "test_up_install.py"
SECONDS = {
    "test_up_install.py": 642,
    "test_up_republish.py": 610,
    "test_status.py": 568,
    "test_up_github_app_existing.py": 24,
    "test_up_github_app.py": 377,
    "test_platform_plan.py": 229,
    "test_up_upgrade.py": 243,
    "test_up_worker.py": 247,
    "test_up_signals.py": 269,
    "test_up_worker_boot.py": 261,
    "test_up_halfway.py": 268,
    "test_up_whole.py": 279,
    "test_up_recovery.py": 286,
    "test_up_apply_failures.py": 374,
    "test_up_whole_function.py": 379,
    "test_up_changes.py": 190,
    "test_up_refusals.py": 189,
    "test_up_cut_short.py": 385,
    "test_update_refused.py": 265,
    "test_update_current.py": 325,
    "test_update_moves.py": 400,
    "test_update_races.py": 447,
    "test_update_edges.py": 466,
    "test_update_cuts.py": 290,
    "test_update_no_worker.py": 280,
    "test_update_unfinished.py": 226,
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
) -> None:
    """A passing file's output is folded away; a failing file's is printed in the open."""
    code = process.returncode
    took = time.monotonic() - began
    text = output.read_text(errors="replace")
    heading = f"{path} ({took:.0f} s, exit {code}{note})"
    if code == 0:
        print(f"::group::{heading}\n{text}\n::endgroup::", flush=True)
    else:
        print(f"{heading}\n{text}\n", flush=True)


def run(
    units: Sequence[str],
    parallel: int,
    starter: Starter = start,
    build: Callable[[], None] = prebuild,
    poll: float = 0.5,
    deadline: float = 600.0,
) -> int:
    """Runs the units, longest first, `parallel` at a time, and returns 1 if any failed.

    The unit with the file that proves the command's own build starts first and makes the
    packages; the others wait until its build is done and then reuse them. If that unit ends
    without saying the build is done, nothing more starts and the run fails. Without that unit
    the packages are built here before anything starts. A process still running when the
    deadline passes, or when this one is interrupted or ends for any reason, is ended, and what
    it has written so far is printed."""
    if parallel < 1:
        raise ValueError("--parallel must be at least 1")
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
    stop = time.monotonic() + deadline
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
                show(path, process, output, began, note)
                failed = failed or process.returncode != 0
                running.remove(item)
            if late and index < len(ordered):
                print("the deadline passed, so the files not yet started are not run")
                failed = True
                index = len(ordered)
    finally:
        for path, process, output, began in running:
            end(process)
            show(path, process, output, began, ", ended with the run")
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 1 if failed else 0


def _interrupted(number: int, frame: object) -> None:
    raise SystemExit(128 + number)


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parallel", type=positive, default=3)
    parser.add_argument("--deadline", type=float, default=600.0, help="seconds before the run ends")
    parser.add_argument("units", nargs="+")
    arguments = parser.parse_args(argv)
    return run(arguments.units, arguments.parallel, deadline=arguments.deadline)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
