"""Start a created container, bound its log and its time, and report how it ended."""

import contextlib
import re
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO, Protocol

from relay_controller.dockerio import SandboxError, docker
from relay_controller.sandbox_memory import MEMORY_KILLED, MemoryLimit


@dataclass(frozen=True)
class Finished:
    """How a container ended: `status` is None when the timeout killed it; `image` is the
    content id of the image it was created from, when docker reported one, and `stopped` the
    reason a watch ended it, if one did."""

    status: int | None
    oom_killed: bool = False
    image: str | None = None
    stopped: str = ""
    limit: MemoryLimit | None = None

    def killed(self) -> str:
        """What to say when the memory limit killed the container."""
        return self.limit.killed() if self.limit is not None else MEMORY_KILLED

    @property
    def memory_killed(self) -> bool:
        """Whether the limit killed the container's own process, which then ended by a signal.
        Docker also flags a container whose child the limit killed, and the process that
        handled it exits on its own."""
        return self.oom_killed and self.status is not None and self.status > 128

    @property
    def lowered_kill(self) -> bool:
        """Whether the memory limit killed the container under a limit this machine had lowered,
        which says nothing of whether the work would have fitted the environment's own figure."""
        return self.memory_killed and self.limit is not None and self.limit.lowered


class Watch(Protocol):
    """Something asked every `interval` seconds while a container runs: it returns a reason to
    end the container, or an empty string."""

    interval: float

    def check(self) -> str: ...


KILLED_SECONDS = 10.0
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def _image(name: str) -> str | None:
    try:
        found = docker("inspect", "--format", "{{.Image}}", name).strip()
    except SandboxError:
        return None
    return found if IMAGE_ID.fullmatch(found) else None


class LogFailed(threading.Event):
    """Set when the log cannot be written; `cause` is the first write error."""

    cause: OSError | None = None

    def fail(self, error: OSError) -> None:
        if self.cause is None:
            self.cause = error
        self.set()


def _drain(
    pipe: BinaryIO, sink: BinaryIO, limit: int, cut: threading.Event, failed: LogFailed
) -> None:
    """Copy the head of the stream to `sink` and keep reading so the writer never blocks."""
    written = 0
    while data := pipe.read1(65536):  # type: ignore[attr-defined]
        room = max(limit - written, 0)
        if not failed.is_set():
            try:
                sink.write(data[:room])
            except OSError as error:
                failed.fail(error)
        written += min(room, len(data))
        if len(data) > room:
            cut.set()


def _finished(name: str) -> Finished:
    fields = docker(
        "inspect",
        "--format",
        "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}} {{.State.Error}}",
        name,
    ).split(maxsplit=3)
    detail = fields[3].strip() if len(fields) > 3 else ""
    if len(fields) < 3 or fields[0] != "exited" or detail:
        raise SandboxError(f"the container did not run to the end: {detail or ' '.join(fields)}")
    try:
        return Finished(int(fields[1]), fields[2] == "true", _image(name))
    except ValueError as error:
        raise SandboxError(f"docker reported an exit status of {fields[1]!r}") from error


@contextlib.contextmanager
def _open_log(log: Path, failed: LogFailed) -> Iterator[BinaryIO]:
    """The log for writing. An open that fails raises SandboxError; a close that fails, because
    buffered bytes cannot be written, marks `failed` like a write that failed."""
    try:
        sink = log.open("wb")
    except OSError as error:
        raise SandboxError(f"could not write the log {log}: {error}") from error
    try:
        yield sink
    finally:
        try:
            sink.close()
        except OSError as error:
            failed.fail(error)


def _kill(client: subprocess.Popen[bytes], name: str) -> None:
    docker("kill", name, check=False)
    with contextlib.suppress(subprocess.TimeoutExpired):
        client.wait(timeout=60)


def _wait(
    client: subprocess.Popen[bytes], name: str, timeout_seconds: float, watch: Watch | None
) -> tuple[bool, str]:
    """Wait for the client to end: whether the time ran out, and the reason a watch gave."""
    if watch is None:
        try:
            client.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            _kill(client, name)
            return True, ""
        return False, ""
    deadline = time.monotonic() + timeout_seconds
    while (left := deadline - time.monotonic()) > 0:
        try:
            client.wait(timeout=min(left, watch.interval))
            return False, ""
        except subprocess.TimeoutExpired:
            if reason := watch.check():
                _kill(client, name)
                return False, reason
    _kill(client, name)
    return True, ""


def start(
    name: str,
    timeout_seconds: float,
    log: Path,
    max_log_bytes: int,
    preface: bytes = b"",
    watch: Watch | None = None,
) -> Finished:
    failed = LogFailed()
    with _open_log(log, failed) as sink:
        try:
            sink.write(preface)
        except OSError as error:
            failed.fail(error)
        try:
            client = subprocess.Popen(
                ["docker", "start", "--attach", name],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            raise SandboxError(f"docker start failed: {error}") from error
        assert client.stdout is not None
        cut = threading.Event()
        reader = threading.Thread(
            target=_drain, args=(client.stdout, sink, max_log_bytes, cut, failed), daemon=True
        )
        reader.start()
        timed_out, stopped = False, ""
        try:
            timed_out, stopped = _wait(client, name, timeout_seconds, watch)
        finally:
            if client.poll() is None:
                docker("kill", name, check=False)
                client.kill()
                # An interrupt inside Popen.wait can leave its lock held, and then only a wait
                # with a limit returns.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    client.wait(timeout=KILLED_SECONDS)
            reader.join(30)
            client.stdout.close()
            if cut.is_set() and not failed.is_set():
                try:
                    sink.write(f"\n[relay: log cut after {max_log_bytes} bytes]\n".encode())
                except OSError as error:
                    failed.fail(error)
    if failed.is_set():
        raise SandboxError(f"could not write the log {log}: {failed.cause}") from failed.cause
    if timed_out:
        return Finished(None)
    return replace(_finished(name), stopped=stopped)
