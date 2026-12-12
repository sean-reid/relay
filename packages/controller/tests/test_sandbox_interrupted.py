"""A create that was cut short must not leave what the daemon finishes.

The docker command is a stand-in whose daemon takes a moment to make a container or a network
and finishes it even when the client that asked is gone, as the real daemon does.
"""

import os
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest

from relay_controller import container, container_start, sandbox_memory, sandbox_net
from relay_controller.container import DockerSandbox
from relay_controller.dockerio import SandboxError, docker, remove

DOCKER = '''#!{python}
import os, sys, time
from pathlib import Path

state = Path(os.environ["STANDIN_STATE"])
args = sys.argv[1:]
with (state / "calls").open("a") as handle:
    handle.write(" ".join(args[:2]) + "\\n")


def named(prefix: str) -> bool:
    return bool(prefix) and any(arg.startswith(prefix) for arg in args)


def finish_later(kind: str, name: str) -> None:
    """The daemon: make the object after a delay whether or not the client is still there."""
    if named(os.environ.get("STANDIN_FAIL", "")):
        print("Error: no such image", file=sys.stderr)
        sys.exit(1)
    (state / f"creating-{name}").write_text("")
    if os.fork() == 0:
        os.setsid()
        time.sleep(float(os.environ["STANDIN_CREATE_SECONDS"]))
        (state / f"{kind}-{name}").write_text("")
        sys.exit(0)
    if named(os.environ.get("STANDIN_CUT", "")):
        sys.exit(130)
    while not (state / f"{kind}-{name}").exists():
        time.sleep(0.02)


def exists(kind: str, name: str) -> bool:
    return (state / f"{kind}-{name}").exists()


def remove(kind: str, name: str) -> None:
    if not exists(kind, name):
        print(f"Error: No such object: {name}", file=sys.stderr)
        sys.exit(1)
    (state / f"{kind}-{name}").unlink()
    print(name)


if args[:2] == ["image", "inspect"]:
    print("[]")
elif args[:1] == ["info"]:
    print("Ubuntu")
elif args[:2] == ["network", "create"]:
    finish_later("network", args[-1])
elif args[:2] == ["network", "rm"]:
    remove("network", args[-1])
elif args[:2] == ["network", "connect"]:
    pass
elif args[:1] == ["create"]:
    finish_later("container", args[args.index("--name") + 1])
elif args[:1] == ["rm"]:
    remove("container", args[-1])
elif args[:2] == ["start", "--attach"]:
    while exists("container", args[-1]):
        time.sleep(0.05)
    sys.exit(137)
elif args[:1] == ["logs"]:
    print("ready")
elif args[:1] == ["inspect"]:
    print("true")
'''

SCRIPT = (
    "import sys\nfrom pathlib import Path\n"
    "from relay_controller import sandbox_memory\n"
    "from relay_controller.container import DockerSandbox\n"
    "sandbox_memory.MEMINFO = Path(sys.argv[5])\n"
    "DockerSandbox('stand-in').run(['sleep', '300'], Path(sys.argv[1]), env={}, files={},"
    " out=Path(sys.argv[2]), gateway_port=int(sys.argv[3]) or None, timeout_seconds=300,"
    " log=Path(sys.argv[4]))\n"
)
RUN = "relay-run-"


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **settings: str) -> Path:
    """Put the stand-in first on the path of this process and of what it starts."""
    state = tmp_path / "state"
    state.mkdir()
    program = tmp_path / "bin" / "docker"
    program.parent.mkdir()
    program.write_text(DOCKER.replace("{python}", sys.executable))
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STANDIN_STATE", str(state))
    monkeypatch.setenv("STANDIN_CREATE_SECONDS", "0.8")
    monkeypatch.setenv("RELAY_SANDBOX_NET", "internal")
    for name, value in settings.items():
        monkeypatch.setenv(f"STANDIN_{name.upper()}", value)
    return state


def left(state: Path) -> list[str]:
    """What the daemon holds once it has had time to finish."""
    time.sleep(1.2)
    return sorted(p.name for p in [*state.glob("container-*"), *state.glob("network-*")])


def removals(state: Path) -> int:
    return (state / "calls").read_text().splitlines().count("rm --force") + (
        (state / "calls").read_text().splitlines().count("network rm")
    )


def interrupted_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str, port: int) -> Path:
    """Run a sandbox against the stand-in in a child, interrupt the child's group when it asks
    for an object that begins with `prefix`, and return the state."""
    state = install(tmp_path, monkeypatch)
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir()
    out.mkdir()
    (tree / "f").write_text("x")
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            SCRIPT,
            str(tree),
            str(out),
            str(port),
            str(tmp_path / "log"),
            str(sandbox_memory.MEMINFO),
        ],
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not list(state.glob(f"creating-{prefix}*")):
            assert time.monotonic() < deadline, "the stand-in was never asked to create it"
            time.sleep(0.01)
        os.killpg(child.pid, signal.SIGINT)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    return state


@pytest.mark.parametrize(
    ("prefix", "port"),
    [(RUN, 0), ("relay-net-", 45000), ("relay-fwd-", 45000)],
    ids=["sandbox", "network", "forwarder"],
)
def test_an_interrupt_during_a_creation_leaves_nothing_the_daemon_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str, port: int
) -> None:
    assert left(interrupted_at(tmp_path, monkeypatch, prefix, port)) == []


def run_sandbox(tmp_path: Path) -> None:
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    DockerSandbox("stand-in").run(
        ["true"],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=30,
        log=tmp_path / "log",
    )


def test_a_create_whose_client_ended_early_is_removed_once_the_daemon_has_made_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = install(tmp_path, monkeypatch, cut=RUN)
    with pytest.raises(SandboxError) as raised:
        run_sandbox(tmp_path)
    assert raised.value.cut
    assert left(state) == []


def test_a_holder_whose_create_ended_early_is_removed_once_the_daemon_has_made_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = install(tmp_path, monkeypatch, cut="relay-hold-")
    with pytest.raises(SandboxError), sandbox_net._socket_gateway("stand-in", 45000):
        pass
    assert left(state) == []


def test_a_forwarder_whose_create_ended_early_is_removed_and_so_is_its_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = install(tmp_path, monkeypatch, cut="relay-fwd-")
    with pytest.raises(SandboxError), sandbox_net._internal_gateway("stand-in", 45000):
        pass
    assert left(state) == []


def test_a_create_that_fails_plainly_is_removed_once_and_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = install(tmp_path, monkeypatch, fail=RUN)
    started = time.monotonic()
    with pytest.raises(SandboxError) as raised:
        run_sandbox(tmp_path)
    assert not raised.value.cut
    assert time.monotonic() - started < 1.5
    assert removals(state) == 1


def test_an_interrupt_before_the_create_is_asked_for_removes_once_and_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = install(tmp_path, monkeypatch)

    def interrupt() -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(container, "_user", interrupt)
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        DockerSandbox("stand-in")._launch(["true"], [], {}, "none", 5, tmp_path / "log")
    assert time.monotonic() - started < 1.5
    assert removals(state) == 1


@pytest.mark.parametrize(
    ("mode", "cut"),
    [("exit 130", True), ("kill", True), ("sleep", True), ("exit 1", False)],
)
def test_docker_says_when_the_client_was_cut_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, cut: bool
) -> None:
    program = tmp_path / "bin" / "docker"
    program.parent.mkdir()
    body = {
        "exit 130": "exit 130",
        "kill": "kill -KILL $$",
        "sleep": "sleep 5",
        "exit 1": "exit 1",
    }[mode]
    program.write_text(f"#!/bin/sh\n{body}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(SandboxError) as raised:
        docker("create", timeout=0.5)
    assert raised.value.cut is cut


def fake(seen: list[tuple[str, ...]], **behaviour: Callable[[int], str]) -> Callable[..., str]:
    """A docker that answers nothing to everything, except where `behaviour` says what to do for
    a command, by its first word, the nth time it is asked."""
    counts: Counter[str] = Counter()

    def run(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        seen.append(args)
        key = f"network {args[1]}" if args[0] == "network" else args[0]
        counts[key] += 1
        action = behaviour.get(key)
        return action(counts[key]) if action else ""

    return run


def interrupting(message: str, *, on: int = 1) -> Callable[[int], str]:
    def act(nth: int) -> str:
        if nth == on:
            raise KeyboardInterrupt(message)
        return ""

    return act


def broken(nth: int) -> str:
    raise SandboxError("the daemon went away")


def test_a_second_interrupt_ends_the_retry_and_not_the_original_exception() -> None:
    seen: list[tuple[str, ...]] = []
    run = fake(seen, rm=interrupting("the second", on=2))
    remove("rm", "--force", "x", after=KeyboardInterrupt("the first"), creating=True, run=run)
    assert len(seen) == 2


def test_a_second_interrupt_leaves_the_network_removal_to_be_tried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        sandbox_net,
        "docker",
        fake(seen, create=interrupting("the first"), rm=interrupting("the second", on=2)),
    )
    with (
        pytest.raises(KeyboardInterrupt, match="the first"),
        sandbox_net._internal_gateway("stand-in", 45000),
    ):
        pass
    assert [args[:2] for args in seen if args[:2] == ("network", "rm")] == [("network", "rm")]


def test_a_failed_forwarder_removal_on_a_normal_exit_still_leaves_the_network_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(sandbox_net, "docker", fake(seen, rm=broken))
    monkeypatch.setattr(sandbox_net, "_ready", lambda name: None)
    with pytest.raises(SandboxError), sandbox_net._internal_gateway("stand-in", 45000):
        pass
    assert [args[:2] for args in seen if args[:2] == ("network", "rm")] == [("network", "rm")]


def test_an_error_in_a_removal_never_replaces_the_exception_that_is_leaving() -> None:
    run = fake([], rm=broken)
    remove("rm", "--force", "x", after=ValueError("the original"), run=run)
    with pytest.raises(SandboxError):
        remove("rm", "--force", "x", run=run)


def test_an_interrupt_in_a_removal_wins_over_an_ordinary_exception_that_is_leaving() -> None:
    run = fake([], rm=interrupting("the stop"))
    with pytest.raises(KeyboardInterrupt, match="the stop"):
        remove("rm", "--force", "x", after=SandboxError("an ordinary failure"), run=run)


@pytest.mark.parametrize("leaving", [KeyboardInterrupt("the first"), SystemExit(3)])
def test_an_interrupt_in_a_removal_does_not_replace_an_interrupt_that_is_leaving(
    leaving: BaseException,
) -> None:
    run = fake([], rm=interrupting("the second"))
    remove("rm", "--force", "x", after=leaving, run=run)


def test_a_stop_during_the_removal_after_a_failed_create_still_stops_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(tmp_path, monkeypatch, fail=RUN)
    monkeypatch.setattr(
        container,
        "docker",
        fake([], rm=interrupting("the stop"), image=lambda nth: "[]", create=broken),
    )
    with pytest.raises(KeyboardInterrupt, match="the stop"):
        DockerSandbox("stand-in")._launch(["true"], [], {}, "none", 5, tmp_path / "log")


def test_an_interrupt_in_a_removal_on_a_normal_exit_comes_out() -> None:
    with pytest.raises(KeyboardInterrupt, match="the only"):
        remove("rm", "--force", "x", run=fake([], rm=interrupting("the only")))


@pytest.mark.parametrize("which", ["holder", "forwarder"])
def test_closing_the_gateway_half_way_removes_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    state = install(tmp_path, monkeypatch)
    if which == "holder":
        gateway = sandbox_net._socket_gateway("stand-in", 45000)
    else:
        gateway = sandbox_net._internal_gateway("stand-in", 45000)
    gateway.__enter__()
    assert list(state.glob("container-*"))
    gateway.gen.close()
    assert left(state) == []


def test_an_interrupt_that_leaves_the_clients_lock_held_still_ends_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Interrupted(subprocess.Popen[bytes]):
        def wait(self, timeout: float | None = None) -> int:
            if timeout == 600:
                self._waitpid_lock.acquire()  # type: ignore[attr-defined]
                raise KeyboardInterrupt("the stop")
            assert timeout is not None, "a wait without a limit never returns now"
            return super().wait(timeout)

    client = tmp_path / "docker"
    client.write_text("#!/bin/sh\nexec sleep 60\n")
    client.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(container_start, "KILLED_SECONDS", 0.2)
    monkeypatch.setattr(container_start, "docker", fake([]))
    monkeypatch.setattr(subprocess, "Popen", Interrupted)
    with pytest.raises(KeyboardInterrupt, match="the stop"):
        container_start.start("x", 600, tmp_path / "log", 1000)
