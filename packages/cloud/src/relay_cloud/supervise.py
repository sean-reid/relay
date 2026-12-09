"""Running a program that must not be killed by accident, and reacting to signals meant for it.

An OpenTofu apply that is stopped halfway can leave a resource half made, so nothing here ever
kills one. The design is small on purpose:

- One handler for SIGINT, SIGHUP and SIGTERM only records the number. It does not print, raise
  or touch the child, so nothing can fail inside it. It is installed before the child is started
  and put back after the child has been reaped.
- A thread reads the child's output into a queue and never stops reading, so the child never
  gets a broken pipe. The main loop wakes several times a second, prints, looks at the recorded
  signals and decides what to do about them.
- If anything unexpected is raised in the main loop, the child is left to finish and the error
  is raised afterwards.
"""

import contextlib
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

WATCHED = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
POLL_SECONDS = 0.2
TIMEOUT_GRACE_SECONDS = 1800
PIPE_GRACE_SECONDS = 5
FORCE_AGAIN_SECONDS = 2.0
HALF_MADE = (
    "The next run finishes what OpenTofu recorded as half made. A function, table, role, user "
    "pool, API or dashboard distribution that it made and did not record, the next run stops "
    "and names. Anything else that was made and not recorded is missed, and may be made again."
)
WAIT_FOR_APPLY = (
    "Stopping an apply halfway is not safe, so I'm letting it finish first. That takes a few "
    "minutes, and a CloudFront distribution up to 15 minutes. I'll stop as soon as it is done. "
    "Press Ctrl-C again to stop it now; that can leave a resource half made. " + HALF_MADE
)
STOP_APPLY = (
    "Stopping OpenTofu now. It starts nothing new and abandons what is in flight, usually within "
    "seconds, so a resource being made can be left half made. Press Ctrl-C once more to force "
    "it, which can leave a resource out of the state."
)
WAIT_FOR_DESTROY = (
    "Stopping a removal halfway is not safe, so I'm letting it finish first. That takes a few "
    "minutes, and a CloudFront distribution up to 15 minutes. I'll stop as soon as it is done. "
    "Press Ctrl-C again to stop it now. What is already removed stays removed, and the next run "
    "plans what is left."
)
STOP_DESTROY = (
    "Stopping OpenTofu now. It starts nothing new and abandons what is in flight, usually within "
    "seconds, so a resource being removed can be left half gone. What is already removed stays "
    "removed. Press Ctrl-C once more to force it, which can leave a lock on the state. The next "
    "run plans what is left."
)
FORCING_DESTROY = "Forcing OpenTofu to stop. It can leave a lock on the state."
STOP_STEP = "Stopping OpenTofu. This step changes nothing in AWS. Press Ctrl-C again to force it."
FORCING = "Forcing OpenTofu to stop. It can leave a resource out of the state."
HOLD_APPLY = (
    "{reason}. Stopping an apply halfway is not safe, so I'm letting it finish and save its "
    "state first, and then I'll stop."
)
STOP_ON_SIGNAL = "{reason}. Stopping OpenTofu. This step changes nothing in AWS."
SLOW_APPLY = (
    "OpenTofu is taking longer than I expected, {minutes} minutes so far. I'm not stopping it: "
    "stopping an apply halfway is not safe. If you do want to stop it, a second Ctrl-C does that."
)
REASONS = {
    signal.SIGHUP: "The terminal closed",
    signal.SIGTERM: "I was asked to stop",
}
_END = object()


@dataclass
class Outcome:
    text: str
    returncode: int
    timed_out: bool
    interrupts: int
    asked: list[int] = field(default_factory=list)


@dataclass
class _State:
    safe: bool
    seconds: int
    started: float = field(default_factory=time.monotonic)
    seen: int = 0
    interrupts: int = 0
    asked: list[int] = field(default_factory=list)
    sent: int = 0
    timed_out: bool = False
    slow_said: bool = False
    kill_at: float | None = None
    force_at: float | None = None
    gone_at: float | None = None
    removing: bool = False


def _send(process: "subprocess.Popen[str]", state: _State) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        process.send_signal(signal.SIGINT)
    state.sent += 1


def _tell(say: Callable[[str], None], text: str) -> None:
    """A failing print never stops the loop."""
    with contextlib.suppress(Exception):
        say(text)


def _react(
    process: "subprocess.Popen[str]", number: int, state: _State, say: Callable[[str], None]
) -> None:
    if number == signal.SIGINT:
        state.interrupts += 1
        level = state.interrupts if state.safe else state.interrupts - 1
        if level == 0:
            _tell(say, WAIT_FOR_DESTROY if state.removing else WAIT_FOR_APPLY)
        elif level == 1:
            if state.sent == 0:
                _send(process, state)
                stop = STOP_DESTROY if state.removing else STOP_APPLY
                _tell(say, STOP_STEP if state.safe else stop)
        else:
            _send(process, state)
            state.force_at = time.monotonic() + FORCE_AGAIN_SECONDS
            _tell(say, FORCING_DESTROY if state.removing else FORCING)
        return
    state.asked.append(number)
    if len(state.asked) > 1:
        return
    reason = REASONS.get(signal.Signals(number), "I was asked to stop")
    if state.safe and state.sent == 0:
        _send(process, state)
        _tell(say, STOP_ON_SIGNAL.format(reason=reason))
    elif not state.safe:
        _tell(say, HOLD_APPLY.format(reason=reason))


def _deadline(process: "subprocess.Popen[str]", state: _State, say: Callable[[str], None]) -> None:
    now = time.monotonic()
    if state.kill_at is not None:
        if now >= state.kill_at and process.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            state.kill_at = None
        return
    if now - state.started < state.seconds or state.timed_out:
        return
    if not state.safe:
        if not state.slow_said:
            state.slow_said = True
            _tell(say, SLOW_APPLY.format(minutes=state.seconds // 60))
        return
    state.timed_out = True
    _send(process, state)
    state.kill_at = now + TIMEOUT_GRACE_SECONDS


def _force(process: "subprocess.Popen[str]", state: _State) -> None:
    """Repeats a forced stop until the child has ended, because two interrupts that reach a busy
    process together count as one."""
    if state.force_at is None or time.monotonic() < state.force_at or process.poll() is not None:
        return
    _send(process, state)
    state.force_at = time.monotonic() + FORCE_AGAIN_SECONDS


def _gone(process: "subprocess.Popen[str]", state: _State) -> bool:
    """The child has ended and something it started still holds its output open."""
    if process.poll() is None:
        return False
    if state.gone_at is None:
        state.gone_at = time.monotonic()
    return time.monotonic() - state.gone_at >= PIPE_GRACE_SECONDS


def _put_back(previous: Mapping[int, Any]) -> None:
    """Puts back every handler, though one that is already back can raise on a new signal."""
    if not previous:
        return
    try:
        signal.signal(signal.SIGINT, previous[signal.SIGINT])
    finally:
        try:
            signal.signal(signal.SIGHUP, previous[signal.SIGHUP])
        finally:
            signal.signal(signal.SIGTERM, previous[signal.SIGTERM])


def run(
    args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    seconds: int,
    safe_to_stop: bool,
    say: Callable[[str], None],
    progress: Callable[[str], bool] | None = None,
    hook: Callable[[str], None] | None = None,
    popen: Callable[..., "subprocess.Popen[str]"] = subprocess.Popen,
    removing: bool = False,
) -> Outcome:
    """Runs the program and returns once it has ended. Raises only after that."""
    received: list[int] = []

    def record(number: int, _frame: Any) -> None:
        received.append(number)

    def at(point: str) -> None:
        if hook is not None:
            hook(point)

    previous: dict[int, Any] = {number: signal.getsignal(number) for number in WATCHED}
    state = _State(safe=safe_to_stop, seconds=seconds, removing=removing)
    lines: list[str] = []
    failure: BaseException | None = None
    process: subprocess.Popen[str] | None = None
    try:
        try:
            for watched in WATCHED:
                signal.signal(watched, record)
        except ValueError:
            previous = {}
        at("before-popen")
        process = popen(
            args,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        output: queue.Queue[Any] = queue.Queue()

        def read() -> None:
            try:
                assert process is not None
                assert process.stdout is not None
                for line in process.stdout:
                    output.put(line)
            except Exception:
                pass
            finally:
                output.put(_END)

        threading.Thread(target=read, daemon=True).start()
        try:
            at("after-popen")
            ended = False
            while not ended:
                try:
                    item = output.get(timeout=POLL_SECONDS)
                except queue.Empty:
                    item = None
                    ended = _gone(process, state)
                if item is _END:
                    ended = True
                elif isinstance(item, str):
                    lines.append(item)
                    if progress is not None and progress(item):
                        _tell(say, item.strip())
                    at("line")
                while state.seen < len(received):
                    arrived = received[state.seen]
                    state.seen += 1
                    _react(process, arrived, state, say)
                _force(process, state)
                _deadline(process, state, say)
        except BaseException as error:
            failure = error
            while True:
                try:
                    _force(process, state)
                    if output.get(timeout=1) is _END:
                        break
                except queue.Empty:
                    if _gone(process, state):
                        break
                except BaseException:
                    continue
        process.wait()
        at("reaped")
    finally:
        _put_back(previous)
    if failure is not None:
        raise failure
    late = received[state.seen :]
    state.interrupts += sum(1 for n in late if n == signal.SIGINT)
    state.asked += [n for n in late if n != signal.SIGINT]
    assert process is not None
    return Outcome(
        "".join(lines), process.returncode, state.timed_out, state.interrupts, state.asked
    )
