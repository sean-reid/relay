"""A moto server on loopback, the command run as a child process, and a terminal for it."""

import contextlib
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest

from aws_sandbox import REGION, Sandbox, assert_sandboxed
from relay_domain.lifecycle import Beat
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle

HERE = Path(__file__).resolve().parent
SERVER = HERE / "stand_in_server.py"
MAIN = HERE / "stand_in_main.py"
ACCOUNT = "123456789012"
REQUIRED = ("tofu", "node", "npm", "uv", "zip", "git")
COMMAND_SECONDS = int(os.environ.get("RELAY_TEST_COMMAND_SECONDS", "900"))
ASKING_SECONDS = float(os.environ.get("RELAY_TEST_ASKING_SECONDS", "3"))


def require_programs() -> None:
    """Skips the end-to-end tests without their programs; RELAY_REQUIRE_TOFU=1 fails instead."""
    missing = [name for name in REQUIRED if shutil.which(name) is None]
    if missing:
        message = f"{', '.join(missing)} not installed, so the end-to-end tests cannot run"
        if os.environ.get("RELAY_REQUIRE_TOFU") == "1":
            pytest.fail(message)
        pytest.skip(message)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Moto:
    """The stand-in server. Nothing here boots a machine, so while `beats` is on a thread plays
    the worker's one visible act: it writes the loop's beat, with the store's own writer, for
    every worker machine that is running. A test that wants a boot that never finishes turns it
    off."""

    def __init__(self, log: Path, control: Path | None = None) -> None:
        self._beats = True
        self._beating = threading.Lock()
        self._beaten: set[tuple[str, str]] = set()
        self._ended = threading.Event()
        self.control = control or log.parent
        self.port = free_port()
        self.endpoint = f"http://127.0.0.1:{self.port}"
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER), "-H", "127.0.0.1", "-p", str(self.port)],
            stdout=log.open("w"),
            stderr=subprocess.STDOUT,
            env={**os.environ, "STAND_IN_CONTROL_DIR": str(self.control)},
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"{self.endpoint}/moto-api/", timeout=2).read()
                threading.Thread(target=self._play_the_worker, daemon=True).start()
                return
            except OSError:
                time.sleep(0.3)
        self.process.kill()
        raise RuntimeError("the stand-in server did not start")

    @property
    def beats(self) -> bool:
        return self._beats

    @beats.setter
    def beats(self, on: bool) -> None:
        """Waits for a beat that is under way, so none lands after this is set to False."""
        with self._beating:
            self._beats = on

    def _play_the_worker(self) -> None:
        while not self._ended.wait(0.5):
            with self._beating:
                if not self._beats:
                    continue
                try:
                    self._beat_for_running_workers()
                except Exception:
                    continue

    def _beat_for_running_workers(self) -> None:
        dynamodb = self.client("dynamodb", key=WORKER_KEY)
        if "relay-main" not in dynamodb.list_tables()["TableNames"]:
            return
        found = self.client("ec2", key=WORKER_KEY).describe_instances(
            Filters=[
                {"Name": "tag:Name", "Values": ["relay-worker"]},
                {"Name": "instance-state-name", "Values": ["running"]},
            ]
        )
        lifecycle = DynamoLifecycle(DynamoRecords("relay-main", dynamodb))
        for reservation in found["Reservations"]:
            for instance in reservation["Instances"]:
                mark = (instance["InstanceId"], str(instance["LaunchTime"]))
                if mark not in self._beaten:
                    at = datetime.now(UTC)
                    lifecycle.beat(Beat(at=at, host=instance["InstanceId"], started_at=at, cycle=0))
                    self._beaten.add(mark)

    def keep_certificates_pending(self) -> None:
        """No certificate is issued until `issue_certificates`, as before the owner's DNS record."""
        (self.control / "unissued").write_text("")

    def give_up_on_certificate(self, arn: str, status: str) -> None:
        """The certificate reports `status`, as ACM does after it gives up on it."""
        (self.control / "certificate-status").write_text(f"{arn} {status}")

    def issue_certificates(self) -> None:
        (self.control / "unissued").unlink(missing_ok=True)

    def hold(self, action: str, spare_key: str = "") -> None:
        """Hold every call of service:Action until release, except the calls that carry the
        access key `spare_key`, which is how a second profile's calls go through."""
        (self.control / f"holdonly-{action}").unlink(missing_ok=True)
        (self.control / f"held-{action}").unlink(missing_ok=True)
        (self.control / f"hold-{action}").write_text(spare_key)

    @contextlib.contextmanager
    def hold_only(self, action: str, naming: str) -> Iterator[None]:
        """Hold the calls of service:Action that name `naming`, as a path segment or as the body's
        Name or FunctionName; the rest go through. The hold ends with the block, passed or failed."""
        (self.control / f"held-{action}").unlink(missing_ok=True)
        (self.control / f"holdonly-{action}").write_text(naming)
        (self.control / f"hold-{action}").write_text("")
        try:
            yield
        finally:
            self.release(action)

    def wait_held(
        self, action: str, seconds: float = 300, reading: "Terminal | None" = None
    ) -> None:
        """Waits for a call to be held. A command on a terminal stops when the terminal's buffer
        is full, so `reading` is drained while this waits."""
        deadline = time.monotonic() + seconds
        while not (self.control / f"held-{action}").exists():
            if time.monotonic() > deadline:
                raise AssertionError(f"no call of {action} was held")
            if reading is not None:
                reading.drain(0.05)
            else:
                time.sleep(0.05)

    def release(self, action: str, *, abandon: bool = False) -> None:
        """Let a held call go on. With abandon the call is dropped unprocessed instead, as when the
        caller has already given up on it and the cut must leave its effect unapplied."""
        if abandon:
            (self.control / f"abandon-{action}").touch()
        (self.control / f"hold-{action}").unlink(missing_ok=True)
        (self.control / f"holdonly-{action}").unlink(missing_ok=True)
        (self.control / f"held-{action}").unlink(missing_ok=True)

    def drop(self, action: str) -> None:
        """Do every call of service:Action and close the connection without the answer."""
        (self.control / f"drop-{action}").touch()

    def drop_once(self, action: str) -> None:
        """Do the next call of service:Action and close the connection without the answer."""
        (self.control / f"dropone-{action}").touch()

    def undrop(self, action: str) -> None:
        (self.control / f"drop-{action}").unlink(missing_ok=True)

    def set_quota(self, default: int, applied: int | None = None) -> None:
        """The vCPUs of standard instances the account is allowed: its applied value, when it has
        one, and the AWS default."""
        (self.control / "quota").write_text(str(default))
        if applied is not None:
            (self.control / "quota-applied").write_text(str(applied))

    def confirm_notices(self, topic: str) -> None:
        """The owner clicks Confirm in the emails AWS sent for this topic."""
        (self.control / f"confirmed-{topic}").touch()

    def unconfirm_notices(self) -> None:
        for path in self.control.glob("confirmed-*"):
            path.unlink()

    def calls(self) -> list[dict[str, str]]:
        """Every call that reached the stand-in since the last `forget_calls`."""
        path = self.control / "calls.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def forget_calls(self) -> None:
        (self.control / "calls.log").unlink(missing_ok=True)

    def writes(self) -> list[dict[str, str]]:
        """The calls since the last `forget_calls` that could change something: any call that is
        not a Get, Describe, List, Head, Query or Scan. The beats the stand-in plays for the
        worker use their own access key and are not the command's."""
        return [c for c in self.calls() if is_write(c) and c.get("key") != WORKER_KEY]

    def set_answer(self, function: str, body: str | None) -> None:
        """What an invoke of the function answers, as the stand-in cannot run its code. Without
        one, the token function's refusal for a run that does not exist."""
        path = self.control / f"answer-{function}"
        if body is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(body)

    def drop_parts(self, *numbers: int) -> None:
        """Each of these upload parts loses its answer once, so the client sends it again."""
        (self.control / "dropparts").write_text(",".join(str(n) for n in numbers))

    def make_unreadable(self, text: str | None) -> None:
        """Every GET of a path that holds `text` fails with a server error until None is given."""
        path = self.control / "unreadable"
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text)

    def deny(self, action: str) -> None:
        """Answer every call of service:Action as a profile that may not make it."""
        (self.control / f"deny-{action}").touch()

    def deny_settings_write(self) -> None:
        """Answer every write of the install's settings object, and no other S3 call, as a
        profile that may not make it."""
        (self.control / "deny-settings-write").touch()

    def allow_settings_write(self) -> None:
        (self.control / "deny-settings-write").unlink(missing_ok=True)

    def allow(self, action: str) -> None:
        (self.control / f"deny-{action}").unlink(missing_ok=True)

    def refuse_settings(self, action: str) -> None:
        """Answer every call of service:Action with InvalidParameterException."""
        (self.control / f"invalid-{action}").touch()

    def accept_settings(self, action: str) -> None:
        (self.control / f"invalid-{action}").unlink(missing_ok=True)

    def reset(self) -> None:
        self.beats = True
        self.forget_calls()
        for path in self.control.glob("answer-*"):
            path.unlink()
        for path in self.control.glob("confirmed-*"):
            path.unlink()
        self._beaten.clear()
        for name in (
            "quota",
            "quota-applied",
            "dropparts",
            "unreadable",
            "unissued",
            "certificate-status",
        ):
            (self.control / name).unlink(missing_ok=True)
        for path in self.control.glob("hold-*"):
            path.unlink()
        for path in self.control.glob("deny-*"):
            path.unlink()
        for path in self.control.glob("invalid-*"):
            path.unlink()
        for path in self.control.glob("held-*"):
            path.unlink()
        for path in self.control.glob("drop-*"):
            path.unlink()
        for path in self.control.glob("dropone-*"):
            path.unlink()
        for path in self.control.glob("abandon-*"):
            path.unlink()
        request = urllib.request.Request(f"{self.endpoint}/moto-api/reset", method="POST")
        urllib.request.urlopen(request, timeout=30).read()

    def stop(self) -> None:
        self._ended.set()
        self.process.terminate()
        self.process.wait(timeout=30)

    def client(
        self, service: str, key: str = "testing", secret: str = "testing", **extra: Any
    ) -> Any:
        """A direct client for setting up and inspecting the stand-in, keys given, nothing read."""
        session: Any = boto3.session.Session(
            aws_access_key_id=key,
            aws_secret_access_key=secret,
            region_name=extra.pop("region_name", REGION),
        )
        return session.client(service, endpoint_url=self.endpoint, **extra)


WORKER_KEY = "stand-in-worker"
READS = re.compile(r"^(Get|Describe|List|Head|BatchGet|TransactGet|AdminGet|Query|Scan|Invoke)")


def is_write(call: dict[str, str]) -> bool:
    """A named action is a read when its name says so. A REST call with no name is a read when
    its method is GET or HEAD, which is how S3, Lambda, API Gateway and CloudFront read."""
    if call["action"]:
        return not READS.match(call["action"].rpartition(":")[2])
    return call["method"] not in ("GET", "HEAD")


@dataclass(frozen=True)
class Released:
    """An earlier version of the command, unpacked beside this one: its own checkout, run with
    its own code, to make an install the way that version made it."""

    main: Path
    env: dict[str, str]


@dataclass
class Result:
    code: int
    output: str


def _take_terminal(fd: int = 0) -> None:
    """Make the pseudo-terminal the child's controlling terminal, so Ctrl-C reaches it as it would
    from a shell."""
    os.setsid()
    fcntl.ioctl(fd, termios.TIOCSCTTY, 0)


def _descendants(pid: int) -> list[int]:
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False
    ).stdout
    children: dict[int, list[int]] = {}
    for line in listing.splitlines():
        child, parent = (int(field) for field in line.split())
        children.setdefault(parent, []).append(child)
    found, queue = [], [pid]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child)
    return found


def end_tree(process: "subprocess.Popen[bytes]") -> None:
    """Ends a command and everything it started. OpenTofu runs in a session of its own, so the
    command's own process group does not reach it."""
    if process.poll() is None:
        for pid in [*_descendants(process.pid), process.pid]:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
    process.wait()


OPEN: "list[Terminal]" = []


def end_open_terminals() -> None:
    """Ends every command a test started and left running, however the test ended."""
    while OPEN:
        OPEN.pop().end()


class Terminal:
    """The command on a pseudo-terminal, so it can ask and the test can answer."""

    def __init__(
        self,
        sandbox: Sandbox,
        args: list[str],
        stop_after: str | None = None,
        *,
        released: Released | None = None,
        command: str = "up",
        argv: list[str] | None = None,
        stdin_text: str | None = None,
    ) -> None:
        """`stdin_text` is what a pipe gives the command on its standard input, while the
        terminal is still its own, as in `output | relay-cloud finish --outputs -`."""
        assert_sandboxed(sandbox)
        master, slave = pty.openpty()
        self.master = master
        self.output = ""
        main = released.main if released else MAIN
        self.process = subprocess.Popen(
            argv
            or [sys.executable, str(main), sandbox.endpoint, stop_after or "-", command, *args],
            stdin=slave if stdin_text is None else subprocess.PIPE,
            stdout=slave,
            stderr=slave,
            env={**sandbox.env, **(released.env if released else {})},
            close_fds=True,
            preexec_fn=lambda: _take_terminal(0 if stdin_text is None else 1),
        )
        os.close(slave)
        if stdin_text is not None:
            assert self.process.stdin is not None
            self.process.stdin.write(stdin_text.encode())
            self.process.stdin.close()
        self._changed = time.monotonic()
        self._answered = 0
        OPEN.append(self)

    def _read(self, wait: float) -> bool:
        if self.master < 0:
            return False
        ready, _, _ = select.select([self.master], [], [], wait)
        if not ready:
            return False
        try:
            data = os.read(self.master, 65536)
        except OSError:
            return False
        self.output += data.decode(errors="replace")
        self._changed = time.monotonic()
        return bool(data)

    def drain(self, wait: float) -> None:
        """Takes in what the command has printed, for up to `wait` seconds."""
        self._read(wait)

    def asking(self) -> bool:
        """The command is alive, has been quiet for a few seconds, and its last line is a question
        with no answer typed yet, so nothing more will come until someone answers."""
        return (
            self.process.poll() is None
            and len(self.output) > self._answered
            and time.monotonic() - self._changed >= ASKING_SECONDS
            and self.output.rsplit("\n", 1)[-1].endswith(": ")
        )

    def end(self) -> None:
        end_tree(self.process)
        if self.master >= 0:
            os.close(self.master)
            self.master = -1

    def wait_for(self, text: str, seconds: float = COMMAND_SECONDS) -> None:
        """Fails, and ends the command, when the text cannot come: the time is up, the command
        has ended, or it sits at a question that is not the one the test expects."""
        deadline = time.monotonic() + seconds
        while text not in self.output:
            gone = self.process.poll() is not None and not self._read(0.2)
            if gone or time.monotonic() > deadline or self.asking():
                why = (
                    "the command ended"
                    if gone
                    else "the command is waiting at its last line"
                    if self.asking()
                    else f"{seconds:.0f} seconds passed"
                )
                shown = self.output[-3000:]
                self.end()
                raise AssertionError(f"never saw {text!r}: {why}. The last screen:\n{shown}")
            self._read(0.5)

    def send(self, line: str) -> None:
        """An answer starts the quiet clock again, so the question it answers is not taken for
        one that is still waiting."""
        self._changed = time.monotonic()
        self._answered = len(self.output)
        os.write(self.master, line.encode() + b"\n")

    def hangup(self) -> None:
        """Close the terminal on the command, as closing its window does."""
        os.close(self.master)
        self.master = -1

    def wait(self) -> Result:
        deadline = time.monotonic() + COMMAND_SECONDS
        while self.process.poll() is None and time.monotonic() < deadline and not self.asking():
            if self.master >= 0:
                self._read(0.2)
            else:
                time.sleep(0.2)
        end_tree(self.process)
        return Result(self.process.wait(), self.output)

    def finish(self) -> Result:
        deadline = time.monotonic() + COMMAND_SECONDS
        while self.process.poll() is None and time.monotonic() < deadline and not self.asking():
            self._read(0.5)
        while self._read(0.2):
            pass
        self.end()
        return Result(self.process.wait(), self.output)


def run_without_terminal(
    sandbox: Sandbox, args: list[str], stop_after: str | None = None, command: str = "up"
) -> Result:
    assert_sandboxed(sandbox)
    done = subprocess.run(
        [sys.executable, str(MAIN), sandbox.endpoint, stop_after or "-", command, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=sandbox.env,
        timeout=COMMAND_SECONDS,
        check=False,
    )
    return Result(done.returncode, done.stdout + done.stderr)


def run_with_yes(
    sandbox: Sandbox,
    args: list[str],
    stop_after: str | None = None,
    answer: str = "yes",
    *,
    released: Released | None = None,
    command: str = "up",
) -> Result:
    terminal = Terminal(sandbox, args, stop_after, released=released, command=command)
    try:
        terminal.wait_for("Type yes to go ahead")
    except AssertionError:
        return terminal.finish()
    terminal.send(answer)
    return terminal.finish()


def objects(moto: Moto) -> dict[str, list[tuple[str, str]]]:
    """Every object version in every bucket, to compare before and after."""
    s3 = moto.client("s3")
    found: dict[str, list[tuple[str, str]]] = {}
    for bucket in s3.list_buckets()["Buckets"]:
        name = bucket["Name"]
        versions = s3.list_object_versions(Bucket=name).get("Versions", [])
        found[name] = sorted((v["Key"], v["VersionId"]) for v in versions)
    return found


def emails(users: list[dict[str, Any]]) -> list[str]:
    return [a["Value"] for u in users for a in u["Attributes"] if a["Name"] == "email"]


SLOW_WAITS = ("aws_cloudfront_distribution.", "aws_s3_bucket_lifecycle_configuration.")


def in_flight(output: str) -> set[str]:
    """Addresses OpenTofu has started creating in this apply and not yet finished."""
    applying = output.partition("Applying the plan.")[2]
    started = set(re.findall(r"^\s*(\S+): Creating\.\.\.", applying, re.MULTILINE))
    done = set(re.findall(r"^\s*(\S+): Creation complete", applying, re.MULTILINE))
    return {address.removeprefix("module.relay.") for address in started - done}


def wait_until_only_held_creates_remain(
    terminal: Terminal, held: tuple[str, ...], seconds: float = 300, quiet: float = 4.0
) -> None:
    """A quick create cut before its id is saved leaves a resource OpenTofu never recorded. So a
    cut waits until the creates in flight are the held ones and the long waits, which have an id
    and are only polling, and until nothing has started for a few seconds, since a create queued
    behind OpenTofu's limit of ten at a time starts the moment one finishes."""
    deadline = time.monotonic() + seconds
    last, changed = "", time.monotonic()
    while True:
        applying = terminal.output.partition("Applying the plan.")[2]
        if applying != last:
            last, changed = applying, time.monotonic()
        loose = [a for a in in_flight(terminal.output) if not a.startswith((*held, *SLOW_WAITS))]
        if not loose and time.monotonic() - changed >= quiet:
            return
        assert time.monotonic() < deadline, terminal.output[-2000:]
        terminal._read(0.2)
