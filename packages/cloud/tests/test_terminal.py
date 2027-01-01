"""The terminal helper ends what it started when a test gives up, and says where it was."""

import os
import sys
import time
from pathlib import Path

import pytest

import stand_in_world
from aws_sandbox import Sandbox
from stand_in_world import Terminal, end_open_terminals

ASKS = """
import subprocess, sys
child = subprocess.Popen(["sleep", "600"], start_new_session=True)
print(f"child={child.pid}", flush=True)
print("Progress so far", flush=True)
answer = input("Your email address: ")
print("got", answer, flush=True)
sys.exit(0)
"""

HIDDEN = """
import getpass, time
getpass.getpass("Key (hidden): ")
time.sleep(4)
print("done", flush=True)
"""

BUSY = """
import subprocess, time
child = subprocess.Popen(["sleep", "600"], start_new_session=True)
print(f"child={child.pid}", flush=True)
while True:
    print("still working", flush=True)
    time.sleep(0.3)
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def child_of(terminal: Terminal) -> int:
    terminal.wait_for("child=")
    return int(terminal.output.split("child=")[1].split()[0])


def gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not alive(pid)


def script(tmp_path: Path, text: str) -> list[str]:
    path = tmp_path / "command.py"
    path.write_text(text)
    return [sys.executable, str(path)]


def test_a_wait_for_a_text_that_cannot_come_ends_the_command_and_shows_the_screen(
    sandbox: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stand_in_world, "ASKING_SECONDS", 1.0)
    terminal = Terminal(sandbox, [], argv=script(tmp_path, ASKS))
    child = child_of(terminal)
    started = time.monotonic()
    with pytest.raises(AssertionError) as raised:
        terminal.wait_for("Type yes to go ahead", seconds=120)
    assert time.monotonic() - started < 30
    message = str(raised.value)
    assert "waiting at its last line" in message
    assert "Progress so far" in message
    assert "Your email address: " in message
    assert terminal.process.poll() is not None
    assert gone(child)


def test_a_wait_that_runs_out_of_time_ends_the_command_and_what_it_started(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    terminal = Terminal(sandbox, [], argv=script(tmp_path, BUSY))
    child = child_of(terminal)
    with pytest.raises(AssertionError, match="passed"):
        terminal.wait_for("never printed", seconds=2)
    assert terminal.process.poll() is not None
    assert gone(child)


def test_a_command_that_ends_without_the_text_fails_the_wait_at_once(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    terminal = Terminal(sandbox, [], argv=script(tmp_path, "print('bye')"))
    with pytest.raises(AssertionError, match="the command ended"):
        terminal.wait_for("hello", seconds=60)


def test_finish_does_not_wait_out_the_clock_for_a_command_stuck_at_a_question(
    sandbox: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stand_in_world, "ASKING_SECONDS", 1.0)
    terminal = Terminal(sandbox, [], argv=script(tmp_path, ASKS))
    child = child_of(terminal)
    done = terminal.finish()
    assert done.code != 0
    assert "Your email address: " in done.output
    assert gone(child)


def test_a_test_that_leaves_a_command_running_has_it_ended_afterwards(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    terminal = Terminal(sandbox, [], argv=script(tmp_path, BUSY))
    child = child_of(terminal)
    end_open_terminals()
    assert terminal.process.poll() is not None
    assert gone(child)


def test_a_slow_command_is_not_taken_for_one_still_asking_after_it_was_answered(
    sandbox: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stand_in_world, "ASKING_SECONDS", 1.0)
    terminal = Terminal(sandbox, [], argv=script(tmp_path, HIDDEN))
    terminal.wait_for("Key (hidden): ")
    terminal.send("secret")
    terminal.wait_for("done", seconds=30)
    assert terminal.finish().code == 0


def test_a_return_sent_twice_is_one_even_when_it_is_split_across_reads() -> None:
    held = stand_in_world.joined("", 'version = "abc"\r')
    held = stand_in_world.joined(held, "\r")
    assert stand_in_world.joined(held, "\n  }\r\r\n50%\r100%\r\n") == (
        'version = "abc"\r\n  }\r\n50%\r100%\r\n'
    )


FILLS_THE_QUEUE = """
import os
rest = (b"y" * 31 + b"\\n") * 2000
while rest:
    rest = rest[os.write(1, rest):]
"""


def test_lines_read_from_a_full_terminal_queue_are_the_lines_written(sandbox: Sandbox) -> None:
    command = Terminal(sandbox, [], argv=[sys.executable, "-c", FILLS_THE_QUEUE])
    time.sleep(0.5)
    done = command.finish()
    assert done.output == ("y" * 31 + "\r\n") * 2000
