"""What the root conftest does about SIGINT: a run started with it ignored gets the default
handler back, and one that an interrupt ends says which test was running."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

IGNORING = (
    "import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_IGN); "
    "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])"
)

INNER = """
import signal


def test_sigint_raises_keyboard_interrupt():
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
"""


def test_a_run_started_with_sigint_ignored_gets_the_default_handler(tmp_path: Path) -> None:
    (tmp_path / "test_inner.py").write_text(INNER)
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            IGNORING,
            "-m",
            "pytest",
            "-q",
            "-p",
            "conftest",
            "-p",
            "no:cacheprovider",
            str(tmp_path),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


INTERRUPTED = """
import _thread
import time


def test_is_cut_short():
    _thread.interrupt_main()
    time.sleep(1)
"""


def test_a_run_ended_by_an_interrupt_names_the_test_and_shows_the_stacks(tmp_path: Path) -> None:
    (tmp_path / "test_inner.py").write_text(INTERRUPTED)
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "conftest",
            "-p",
            "no:cacheprovider",
            tmp_path,
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert "The last tests started: " in done.stdout
    assert "test_inner.py::test_is_cut_short" in done.stdout
    assert "Thread MainThread:" in done.stdout


def test_a_run_pytest_ends_itself_is_not_reported_as_an_interrupt(tmp_path: Path) -> None:
    (tmp_path / "test_inner.py").write_text("import no_such_module\n")
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "conftest",
            "-p",
            "no:cacheprovider",
            tmp_path,
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert "The last tests started" not in done.stdout
