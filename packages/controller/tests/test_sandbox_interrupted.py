"""An interrupt that cuts a `docker create` short must not leave what the daemon finishes.

The docker command is a stand-in whose daemon takes a moment to make a container or a network
and finishes it even when the client that asked is killed, as the real daemon does.
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

DOCKER = '''#!{python}
import os, sys, time
from pathlib import Path

state = Path(os.environ["STANDIN_STATE"])
args = sys.argv[1:]


def finish_later(kind: str, name: str) -> None:
    """The daemon: make the object after a delay whether or not the client is still there."""
    (state / f"creating-{name}").write_text("")
    if os.fork() == 0:
        os.setsid()
        time.sleep(float(os.environ["STANDIN_CREATE_SECONDS"]))
        (state / f"{kind}-{name}").write_text("")
        sys.exit(0)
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
elif args[:1] == ["start"]:
    pass
elif args[:1] == ["logs"]:
    print("ready")
elif args[:1] == ["kill"]:
    pass
elif args[:1] == ["inspect"]:
    print("true")
'''

SCRIPT = (
    "import sys\nfrom pathlib import Path\n"
    "from relay_controller.container import DockerSandbox\n"
    "DockerSandbox('stand-in').run(['sleep', '300'], Path(sys.argv[1]), env={}, files={},"
    " out=Path(sys.argv[2]), gateway_port=int(sys.argv[3]) or None, timeout_seconds=300,"
    " log=Path(sys.argv[4]))\n"
)


def interrupted_at(tmp_path: Path, prefix: str, port: int) -> Path:
    """Run a sandbox against the stand-in, interrupt it when it starts to create an object that
    begins with `prefix`, and return the stand-in's state once the child has ended and the daemon
    has had time to finish."""
    state = tmp_path / "state"
    state.mkdir()
    program = tmp_path / "bin" / "docker"
    program.parent.mkdir()
    program.write_text(DOCKER.replace("{python}", sys.executable))
    program.chmod(0o755)
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir()
    out.mkdir()
    (tree / "f").write_text("x")
    child = subprocess.Popen(
        [sys.executable, "-c", SCRIPT, str(tree), str(out), str(port), str(tmp_path / "log")],
        start_new_session=True,
        env={
            **os.environ,
            "PATH": f"{program.parent}{os.pathsep}{os.environ['PATH']}",
            "STANDIN_STATE": str(state),
            "STANDIN_CREATE_SECONDS": "0.8",
            "RELAY_SANDBOX_NET": "internal",
        },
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
    time.sleep(1.2)
    return state


@pytest.mark.parametrize(
    ("prefix", "port"),
    [("relay-run-", 0), ("relay-net-", 45000), ("relay-fwd-", 45000)],
    ids=["sandbox", "network", "forwarder"],
)
def test_an_interrupt_during_a_creation_leaves_nothing_the_daemon_finishes(
    tmp_path: Path, prefix: str, port: int
) -> None:
    state = interrupted_at(tmp_path, prefix, port)
    assert sorted(p.name for p in state.glob("container-*")) == []
    assert sorted(p.name for p in state.glob("network-*")) == []
