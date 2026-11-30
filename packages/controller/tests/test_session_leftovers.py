"""The leftover checks of the sandbox tests see this session's objects and no other session's."""

import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_fixtures import (
    SESSION_LABEL,
    first,
    labelled,
    leftovers,
    named_leftovers,
    session_env,
    session_temp,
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


def test_a_sandbox_container_with_no_session_label_is_a_leftover_by_name(
    docker_image: str, made: list[str]
) -> None:
    name = f"relay-fwd-{uuid.uuid4().hex[:12]}"
    create(docker_image, made, name, *SANDBOX)
    assert named_leftovers() == [name]
    assert leftovers() == []


def test_a_socket_directory_under_the_session_directory_is_a_leftover() -> None:
    temp = session_temp()
    if temp is None:
        pytest.skip("a socket path under the session directory would be too long")
    mine = Path(tempfile.mkdtemp(prefix="relay-sock-", dir=temp))
    elsewhere = Path(tempfile.mkdtemp(prefix="relay-sock-", dir=temp.parent))
    try:
        assert leftovers() == [str(mine)]
    finally:
        mine.rmdir()
        elsewhere.rmdir()
    assert leftovers() == []


def test_a_child_labels_what_its_sandbox_creates_with_this_session(made: list[str]) -> None:
    name = f"relay-net-{uuid.uuid4().hex[:12]}"
    made.append(name)
    code = (
        "import sys\n"
        "from relay_controller import sandbox_net\n"
        "from relay_controller.dockerio import docker\n"
        "docker('network', 'create', '--internal', *sandbox_net.label_options(None), sys.argv[1])\n"
    )
    subprocess.run(
        [sys.executable, "-c", code, name], check=True, env={**os.environ, **session_env()}
    )
    assert len(leftovers()) == 1
    assert named_leftovers() == [name]
