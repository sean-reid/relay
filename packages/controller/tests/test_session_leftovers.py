"""The leftover checks of the sandbox tests see this session's objects and no other session's."""

import os
import signal
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import sandbox_fixtures
from sandbox_fixtures import (
    SESSION,
    SESSION_LABEL,
    SHIM,
    first,
    labelled,
    leftovers,
    named_leftovers,
    sandbox_ids,
    session_env,
    session_temp,
    wait_for,
)

from relay_controller.dockerio import docker

pytestmark = pytest.mark.docker

OTHER = f"{SESSION_LABEL}={uuid.uuid4().hex}"
SANDBOX = ["--label", "relay.sandbox=1"]


@pytest.fixture
def made() -> Iterator[list[str]]:
    names: list[str] = []
    yield names
    for name in names:
        docker("rm", "--force", "--volumes", name, check=False)
        docker("network", "rm", name, check=False)


def create(image: str, made: list[str], name: str, *options: str) -> str:
    made.append(name)
    docker("create", "--name", name, *options, "--entrypoint", "sleep", image, "300")
    docker("start", name)
    return docker("ps", "--all", "--quiet", "--filter", f"name=^{name}$").strip()


def test_a_container_this_session_leaves_is_a_leftover(docker_image: str, made: list[str]) -> None:
    identifier = create(docker_image, made, f"relay-run-{uuid.uuid4().hex[:12]}", *labelled())
    assert leftovers() == [identifier]
    assert named_leftovers() == [made[0]]
    assert first("--filter", f"name=^{made[0]}$") == made[0]
    docker("rm", "--force", made[0])
    assert leftovers() == []
    assert named_leftovers() == []


def test_a_network_this_session_leaves_is_a_leftover(made: list[str]) -> None:
    name = f"relay-net-{uuid.uuid4().hex[:12]}"
    made.append(name)
    docker("network", "create", "--internal", *labelled(), name)
    assert len(leftovers()) == 1
    assert named_leftovers() == [name]
    docker("network", "rm", name)
    assert leftovers() == []


def test_a_container_another_session_owns_is_ignored(docker_image: str, made: list[str]) -> None:
    name = f"relay-run-{uuid.uuid4().hex[:12]}"
    create(docker_image, made, name, *SANDBOX, "--label", OTHER)
    network = f"relay-net-{uuid.uuid4().hex[:12]}"
    made.append(network)
    docker("network", "create", "--internal", *SANDBOX, "--label", OTHER, network)
    assert leftovers() == []
    assert named_leftovers() == []
    assert first("--filter", f"name=^{name}$") == ""
    assert first("--filter", f"name=^{network}$", kind="network") == ""


def test_a_container_with_no_session_label_is_a_leftover_by_name_under_a_pattern_of_its_own(
    docker_image: str, made: list[str]
) -> None:
    tag = uuid.uuid4().hex[:12]
    pattern = f"^ownertest-{tag}-"
    create(docker_image, made, f"ownertest-{tag}-bare")
    create(docker_image, made, f"ownertest-{tag}-mine", "--label", f"{SESSION_LABEL}={SESSION}")
    create(docker_image, made, f"ownertest-{tag}-other", "--label", OTHER)
    assert sorted(named_leftovers(pattern)) == [f"ownertest-{tag}-bare", f"ownertest-{tag}-mine"]


def test_a_sandbox_object_with_no_session_label_is_a_leftover_and_another_sessions_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {
        "ps": f"aaa {SESSION}\nbbb \nccc {OTHER.partition('=')[2]}\n",
        "network": f"ddd {OTHER.partition('=')[2]}\neee \n",
    }
    monkeypatch.setattr(sandbox_fixtures, "docker", lambda command, *_, **__: rows[command])
    assert sandbox_ids() == ({"aaa", "bbb"}, {"eee"})


def test_a_socket_directory_under_the_session_directory_is_a_leftover() -> None:
    temp = session_temp()
    nested = Path(tempfile.mkdtemp(prefix="w-", dir=temp))
    mine = Path(tempfile.mkdtemp(prefix="relay-sock-", dir=nested))
    elsewhere: Path | None = None
    try:
        elsewhere = Path(tempfile.mkdtemp(prefix="relay-sock-", dir=temp.parent))
        assert leftovers() == [str(mine)]
    finally:
        mine.rmdir()
        nested.rmdir()
        if elsewhere:
            elsewhere.rmdir()
    assert leftovers() == []


def test_a_child_labels_what_both_sandbox_modules_create_with_this_session() -> None:
    code = (
        "from relay_controller import container, sandbox_net\n"
        "print(container.label_options(None))\n"
        "print(sandbox_net.label_options(None))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **session_env()},
    )
    lines = done.stdout.splitlines()
    assert len(lines) == 2
    assert all(f"{SESSION_LABEL}={SESSION}" in line for line in lines)


def test_a_sandbox_run_by_a_child_carries_the_session_label(
    docker_image: str, tree: Path, out: Path, tmp_path: Path, listeners: tuple[int, int]
) -> None:
    script = (
        "import sys\nfrom pathlib import Path\n"
        "from relay_controller.container import DockerSandbox\n"
        "DockerSandbox(sys.argv[1]).run(['sleep', '300'], Path(sys.argv[2]), env={}, files={},"
        " out=Path(sys.argv[3]), gateway_port=int(sys.argv[4]), timeout_seconds=300,"
        " log=Path(sys.argv[5]))\n"
    )
    argv = [docker_image, str(tree), str(out), str(listeners[0]), str(tmp_path / "log")]
    child = subprocess.Popen(
        [sys.executable, "-c", script, *argv],
        start_new_session=True,
        env={**os.environ, **session_env()},
    )
    try:
        wait_for(lambda: first("--filter", "name=^relay-run-"))
        assert len(leftovers()) >= 2
        assert named_leftovers()
    finally:
        os.killpg(child.pid, signal.SIGINT)
        child.wait(timeout=60)
    assert leftovers() == []
    assert named_leftovers() == []


def test_a_child_whose_session_label_does_not_apply_stops_with_a_line_naming_the_shim(
    tmp_path: Path,
) -> None:
    script = tmp_path / "break.py"
    script.write_text(
        "import runpy, sys\n"
        "sys.modules['relay_controller'] = None\n"
        f"runpy.run_path({str(SHIM / 'sitecustomize.py')!r})\n"
    )
    done = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        env={**os.environ, **session_env()},
    )
    assert done.returncode == 3
    assert done.stderr.startswith("session_shim: the session label did not apply")
