"""What happens to a running tofu when signals arrive, with a fake tofu child and the real `say`
writing to a real pseudo-terminal.

The signal is fired from a seam at the exact point under test, never after a sleep. The fake child
logs every SIGINT it gets, logs "finished" if it runs to its own end, and logs "end" on any exit
it can catch, which a SIGKILL would prevent.
"""

import io
import os
import pty
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from relay_cloud import prompts, signals, supervise
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.tofu import Tofu

FAKE = """#!/bin/bash
log="$FAKE_LOG"
trap 'echo int >> "$log"; if [ "$(grep -c int "$log")" = "$FAKE_EXIT_ON_INT" ]; then exit 130; fi' INT
trap 'echo end >> "$log"' EXIT
echo "own $$ $(ps -o pgid= -p $$ | tr -d ' ')" >> "$log"
for i in $(seq 1 "${FAKE_LINES:-30}"); do
  echo "line $i: Creating..."
  sleep "${FAKE_SLEEP:-0.02}"
done
echo finished >> "$log"
"""
POINTS = ("before-popen", "inside-popen", "after-popen", "line", "reaped")
SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)


class Signalling(io.FileIO):
    """The terminal's raw write, which fires a signal from inside a print, while the buffered
    writer holds its lock, as a signal can arrive at any instruction."""

    def __init__(self, fd: int, number: int | None) -> None:
        super().__init__(fd, "w", closefd=True)
        self.number = number

    def write(self, data: Any) -> int:
        if self.number is not None:
            number, self.number = self.number, None
            fire(number)
        return super().write(data)


class Screen:
    """The real `say` goes to the slave end of a pseudo-terminal; this reads the other end."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.master, slave = pty.openpty()
        self.text = ""
        self.open = True
        self.monkeypatch = monkeypatch
        self.slave_fd = slave
        self.slave = os.fdopen(slave, "w")
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        while self.open:
            ready, _, _ = select.select([self.master], [], [], 0.1)
            if not ready:
                continue
            try:
                data = os.read(self.master, 65536)
            except OSError:
                return
            if not data:
                return
            self.text += data.decode(errors="replace")

    def fire_inside_the_next_print(self, number: int) -> None:
        raw = Signalling(os.dup(self.slave_fd), number)
        self.slave = io.TextIOWrapper(io.BufferedWriter(raw), line_buffering=True)

    def attach(self) -> None:
        """Called inside the test, because pytest puts its own capture on sys.stdout around each
        phase of a test and would otherwise take the real `say` away from the terminal."""
        self.monkeypatch.setattr(sys, "stdout", self.slave)
        self.monkeypatch.setattr(sys, "stderr", self.slave)

    def close(self) -> None:
        """The terminal goes away, as when its window is closed."""
        self.open = False
        self.reader.join()
        os.close(self.master)


@pytest.fixture
def screen(monkeypatch: pytest.MonkeyPatch) -> Iterator[Screen]:
    shown = Screen(monkeypatch)
    yield shown
    if shown.open:
        shown.close()


class Child:
    def __init__(self, tmp_path: Path, **fake: str) -> None:
        tool = tmp_path / "bin"
        tool.mkdir()
        (tool / "tofu").write_text(FAKE)
        (tool / "tofu").chmod(0o755)
        self.log = tmp_path / "log"
        self.log.write_text("")
        self.env = {"PATH": f"{tool}:/usr/bin:/bin", "FAKE_LOG": str(self.log), **fake}
        self.tmp = tmp_path
        self.process: subprocess.Popen[str]
        self.sent: list[int] = []

    def runner(self, hook: Callable[[str], None] | None = None, popen: Any = None) -> Tofu:
        factory = popen or subprocess.Popen

        def start(*args: Any, **kwargs: Any) -> "subprocess.Popen[str]":
            self.process = factory(*args, **kwargs)
            original = self.process.send_signal

            def record(number: int) -> None:
                self.sent.append(number)
                original(number)

            self.process.send_signal = record  # type: ignore[method-assign]
            return self.process

        return Tofu(self.tmp, self.tmp, self.env, prompts.say, hook=hook, popen=start)

    def code(self) -> int:
        """How the child ended: never -9, which is a SIGKILL."""
        return self.process.wait()

    def seen(self) -> list[str]:
        return self.log.read_text().split()

    def ints(self) -> int:
        return self.seen().count("int")


def fire(*numbers: int) -> None:
    for number in numbers:
        os.kill(os.getpid(), number)


def at(point: str, *numbers: int) -> Callable[[str], None]:
    """A hook that fires the signals the first time the run reaches the point."""
    done: list[str] = []

    def hook(reached: str) -> None:
        if reached == point and not done:
            done.append(point)
            fire(*numbers)

    return hook


class Firing(subprocess.Popen[str]):
    """Fires a SIGHUP inside Popen.__init__, after the fork and before `process` is assigned."""

    number = signal.SIGHUP

    def _execute_child(self, *args: Any, **kwargs: Any) -> None:
        super()._execute_child(*args, **kwargs)  # type: ignore[misc]
        fire(self.number)


def run(screen: Screen, runner: Tofu, *, apply: bool, seconds: int = 60) -> None:
    screen.attach()
    runner._run(["x"], what="testing", seconds=seconds, progress=True, safe_to_stop=not apply)


def expected(number: int) -> type[BaseException]:
    return KeyboardInterrupt if number == signal.SIGINT else Terminated


@pytest.mark.parametrize("number", SIGNALS)
@pytest.mark.parametrize("point", POINTS)
def test_a_signal_at_any_point_of_an_apply_never_reaches_or_kills_the_child(
    tmp_path: Path, screen: Screen, point: str, number: signal.Signals
) -> None:
    child = Child(tmp_path)
    if point == "inside-popen":
        Firing.number = number
        runner = child.runner(popen=Firing)
    else:
        runner = child.runner(hook=at(point, number))
    with pytest.raises(expected(number)):
        run(screen, runner, apply=True)
    assert child.ints() == 0
    assert child.seen()[-2:] == ["finished", "end"]
    assert child.code() == 0


@pytest.mark.parametrize("number", SIGNALS)
@pytest.mark.parametrize("point", POINTS)
def test_a_signal_at_any_point_of_a_plan_sends_one_interrupt_and_never_kills(
    tmp_path: Path, screen: Screen, point: str, number: signal.Signals
) -> None:
    child = Child(tmp_path, FAKE_EXIT_ON_INT="1")
    if point == "inside-popen":
        Firing.number = number
        runner = child.runner(popen=Firing)
    else:
        runner = child.runner(hook=at(point, number))
    with pytest.raises(expected(number)):
        run(screen, runner, apply=False)
    assert child.code() in (0, 130, -signal.SIGINT)
    if point == "reaped":
        assert child.ints() == 0
    elif point == "line":
        assert child.ints() == 1, child.seen()


@pytest.mark.parametrize("apply", [True, False])
def test_the_old_handlers_are_back_after_every_run(
    tmp_path: Path, screen: Screen, apply: bool
) -> None:
    before = {n: signal.getsignal(n) for n in SIGNALS}
    child = Child(tmp_path, FAKE_LINES="3")
    run(screen, child.runner(), apply=apply)
    assert {n: signal.getsignal(n) for n in SIGNALS} == before


def test_a_signal_after_the_child_ended_and_before_the_handlers_are_back_ends_the_run(
    tmp_path: Path, screen: Screen
) -> None:
    child = Child(tmp_path, FAKE_LINES="3")
    with pytest.raises(Terminated) as raised:
        run(screen, child.runner(hook=at("reaped", signal.SIGTERM)), apply=True)
    assert raised.value.signum == signal.SIGTERM
    assert child.seen()[-2:] == ["finished", "end"]


def test_a_signal_after_the_old_handlers_are_back_still_ends_the_run(
    tmp_path: Path, screen: Screen
) -> None:
    child = Child(tmp_path, FAKE_LINES="3")

    def run_then_hang_up() -> None:
        run(screen, child.runner(), apply=True)
        fire(signal.SIGHUP)
        time.sleep(1)

    with signals.ending_on_hangup(), pytest.raises(Terminated):
        run_then_hang_up()


@pytest.mark.parametrize("round_", range(25))
def test_a_burst_of_hangups_while_lines_are_being_printed_never_kills_an_apply(
    tmp_path: Path, screen: Screen, round_: int
) -> None:
    child = Child(tmp_path, FAKE_LINES="60", FAKE_SLEEP="0.005")
    stop = threading.Event()

    def burst() -> None:
        sent = 0
        while not stop.is_set() and sent < 400:
            os.kill(os.getpid(), (signal.SIGHUP, signal.SIGTERM)[sent % 2])
            sent += 1
            time.sleep(0.0005)

    sender = threading.Thread(target=burst)
    kept = {n: signal.signal(n, signal.SIG_IGN) for n in (signal.SIGHUP, signal.SIGTERM)}
    sender.start()
    try:
        with pytest.raises(Terminated):
            run(screen, child.runner(), apply=True)
    finally:
        stop.set()
        sender.join()
        for number, handler in kept.items():
            signal.signal(number, handler)
    assert child.ints() == 0
    assert child.seen()[-2:] == ["finished", "end"]


def test_a_burst_while_the_terminal_goes_away_does_not_stop_the_loop(
    tmp_path: Path, screen: Screen
) -> None:
    child = Child(tmp_path, FAKE_LINES="60", FAKE_SLEEP="0.005")
    lines = [0]

    def hook(point: str) -> None:
        if point == "line":
            lines[0] += 1
            if lines[0] == 10:
                screen.close()
            if lines[0] % 5 == 0:
                fire(signal.SIGHUP)

    with pytest.raises(Terminated):
        run(screen, child.runner(hook=hook), apply=True)
    assert child.seen()[-2:] == ["finished", "end"]


def test_two_ctrl_c_back_to_back_send_the_child_exactly_one_interrupt(
    tmp_path: Path, screen: Screen
) -> None:
    child = Child(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run(screen, child.runner(hook=at("line", signal.SIGINT, signal.SIGINT)), apply=True)
    assert child.ints() == 1
    assert child.seen()[-2:] == ["finished", "end"]
    time.sleep(0.3)
    assert screen.text.count("letting it finish first") == 1
    assert screen.text.count("Stopping OpenTofu now") == 1


def test_the_third_ctrl_c_forces_an_apply(
    tmp_path: Path, screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervise, "FORCE_AGAIN_SECONDS", 600.0)
    child = Child(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run(screen, child.runner(hook=at("line", *[signal.SIGINT] * 3)), apply=True)
    assert child.sent == [signal.SIGINT, signal.SIGINT]
    assert "end" in child.seen()


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_a_forced_stop_works_when_both_interrupts_reach_a_busy_child_as_one(
    tmp_path: Path, screen: Screen, error: type[BaseException]
) -> None:
    """Also when something unexpected is raised in the loop after the stop was forced."""
    child = Child(tmp_path, FAKE_EXIT_ON_INT="2", FAKE_LINES="1000")

    def wake() -> None:
        while len(child.sent) < 2:
            time.sleep(0.01)
        os.kill(child.process.pid, signal.SIGCONT)

    def hook(reached: str) -> None:
        if reached == "line" and not child.sent and not waker.is_alive():
            os.kill(child.process.pid, signal.SIGSTOP)
            waker.start()
            fire(*[signal.SIGINT] * 3)
        elif reached == "line" and len(child.sent) == 2 and error is RuntimeError:
            raise RuntimeError("unexpected")

    waker = threading.Thread(target=wake, daemon=True)
    with pytest.raises(error):
        run(screen, child.runner(hook=hook), apply=True)
    assert child.code() == 130
    assert child.ints() == 2
    assert len(child.sent) >= 3
    assert "finished" not in child.seen()


def test_two_ctrl_c_back_to_back_on_a_plan_stop_it_and_force_it(
    tmp_path: Path, screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervise, "FORCE_AGAIN_SECONDS", 600.0)
    child = Child(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run(screen, child.runner(hook=at("line", signal.SIGINT, signal.SIGINT)), apply=False)
    assert child.sent == [signal.SIGINT, signal.SIGINT]
    assert "end" in child.seen()


@pytest.mark.parametrize(("apply", "ints"), [(False, 1), (True, 0)])
def test_a_hangup_then_ctrl_c_never_forces_a_plan_or_an_apply(
    tmp_path: Path, screen: Screen, apply: bool, ints: int
) -> None:
    child = Child(tmp_path, FAKE_EXIT_ON_INT="0")
    hook = at("line", signal.SIGHUP, signal.SIGINT)
    with pytest.raises(Terminated):
        run(screen, child.runner(hook=hook), apply=apply)
    assert len(child.sent) == ints
    assert "end" in child.seen()


def test_an_error_raised_inside_the_loop_during_an_apply_lets_the_child_finish(
    tmp_path: Path, screen: Screen
) -> None:
    child = Child(tmp_path)
    count = [0]

    def hook(point: str) -> None:
        if point == "line":
            count[0] += 1
            if count[0] == 3:
                raise RuntimeError("unexpected")

    with pytest.raises(RuntimeError, match="unexpected"):
        run(screen, child.runner(hook=hook), apply=True)
    assert child.ints() == 0
    assert child.seen()[-2:] == ["finished", "end"]


def test_an_apply_that_runs_past_its_limit_is_waited_for_and_never_signalled(
    tmp_path: Path, screen: Screen
) -> None:
    child = Child(tmp_path, FAKE_LINES="100", FAKE_SLEEP="0.03")
    run(screen, child.runner(), apply=True, seconds=1)
    assert child.ints() == 0
    assert child.seen()[-2:] == ["finished", "end"]
    time.sleep(0.2)
    assert screen.text.count("taking longer than I expected") == 1


def test_a_plan_that_runs_past_its_limit_is_stopped_once(tmp_path: Path, screen: Screen) -> None:
    child = Child(tmp_path, FAKE_LINES="100", FAKE_SLEEP="0.03", FAKE_EXIT_ON_INT="1")
    with pytest.raises(CloudError, match="stopped waiting for OpenTofu"):
        run(screen, child.runner(), apply=False, seconds=1)
    assert child.ints() == 1


def test_the_child_has_its_own_session_so_the_terminal_never_reaches_it(
    tmp_path: Path, screen: Screen
) -> None:
    child = Child(tmp_path, FAKE_LINES="2")
    run(screen, child.runner(), apply=True)
    own = next(
        line.split() for line in child.log.read_text().splitlines() if line.startswith("own")
    )
    pid, group = int(own[1]), int(own[2])
    assert group == pid
    assert group != os.getpgid(0)
    assert group != os.getpid()


def test_progress_and_messages_reach_the_real_terminal(tmp_path: Path, screen: Screen) -> None:
    child = Child(tmp_path, FAKE_LINES="5")
    with pytest.raises(KeyboardInterrupt):
        run(screen, child.runner(hook=at("line", signal.SIGINT)), apply=True)
    time.sleep(0.3)
    assert "line 1: Creating..." in screen.text
    assert supervise.WAIT_FOR_APPLY[:40] in screen.text.replace("\r\n", " ")


def test_output_that_is_not_text_never_stops_the_reading_of_an_apply(tmp_path: Path) -> None:
    """More than a pipe holds, so a child nobody reads would hang."""
    script = r"printf '\377\n'; head -c 300000 /dev/zero | tr '\0' 'a'; echo; echo finished"
    done = supervise.run(
        ["/bin/bash", "-c", script],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        seconds=60,
        safe_to_stop=False,
        say=lambda _: None,
    )
    assert done.returncode == 0
    assert done.text.endswith("finished\n")


@pytest.mark.parametrize("broken", [False, True])
def test_a_child_that_ended_is_not_waited_for_when_its_output_stays_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    monkeypatch.setattr(supervise, "PIPE_GRACE_SECONDS", 0.5)

    def hook(point: str) -> None:
        if broken and point == "line":
            raise RuntimeError("broken")

    def start() -> supervise.Outcome:
        return supervise.run(
            ["/bin/bash", "-c", "sleep 20 & echo finished"],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin"},
            seconds=60,
            safe_to_stop=False,
            say=lambda _: None,
            hook=hook,
        )

    began = time.monotonic()
    if broken:
        with pytest.raises(RuntimeError, match="broken"):
            start()
    else:
        assert start().text == "finished\n"
    assert time.monotonic() - began < 10


def test_a_plan_that_ignores_its_stop_is_killed_with_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervise, "TIMEOUT_GRACE_SECONDS", 0.5)
    done = supervise.run(
        ["/bin/bash", "-c", "trap '' INT; sleep 20 & echo $!; wait; sleep 20"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        seconds=1,
        safe_to_stop=True,
        say=lambda _: None,
    )
    assert done.timed_out
    assert done.returncode == -signal.SIGKILL
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", done.text.strip()], capture_output=True, text=True, check=False
    )
    assert state.stdout.strip() in {"", "Z"}


def test_a_signal_while_the_handlers_are_put_back_leaves_none_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = signal.signal
    before = [signal.getsignal(number) for number in SIGNALS]
    reaped: list[str] = []

    def set_and_fire(number: int, handler: Any) -> Any:
        old = real(number, handler)
        if reaped and number == signal.SIGINT:
            raise KeyboardInterrupt
        return old

    monkeypatch.setattr(signal, "signal", set_and_fire)
    with pytest.raises(KeyboardInterrupt):
        supervise.run(
            ["/bin/bash", "-c", "true"],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin"},
            seconds=60,
            safe_to_stop=False,
            say=lambda _: None,
            hook=lambda point: reaped.append(point) if point == "reaped" else None,
        )
    assert [signal.getsignal(number) for number in SIGNALS] == before


def test_the_apply_message_says_what_a_stop_does() -> None:
    assert "starts nothing new" in supervise.STOP_APPLY
    assert "abandons what is in flight" in supervise.STOP_APPLY


@pytest.mark.parametrize("number", SIGNALS)
def test_a_signal_that_arrives_inside_a_print_never_kills_an_apply(
    tmp_path: Path, screen: Screen, number: signal.Signals
) -> None:
    child = Child(tmp_path)
    screen.fire_inside_the_next_print(number)
    with pytest.raises(expected(number)):
        run(screen, child.runner(), apply=True)
    assert child.ints() == 0
    assert child.seen()[-2:] == ["finished", "end"]
    assert child.code() == 0


@pytest.mark.parametrize("number", SIGNALS)
def test_a_signal_that_arrives_inside_a_print_never_kills_a_plan_either(
    tmp_path: Path, screen: Screen, number: signal.Signals
) -> None:
    child = Child(tmp_path, FAKE_EXIT_ON_INT="1")
    screen.fire_inside_the_next_print(number)
    with pytest.raises(expected(number)):
        run(screen, child.runner(), apply=False)
    assert child.code() in (0, 130, -signal.SIGINT)
