import stat
import sys
from pathlib import Path

import pytest
from sandbox_fixtures import Run, connect, first, running, serving, snapshot, stop, wait_for

from relay_controller.container import DockerSandbox, RefusedError, SandboxError
from relay_controller.dockerio import docker

pytestmark = pytest.mark.docker


def test_a_directory_left_unreadable_keeps_its_files(run: Run, tree: Path) -> None:
    status, _ = run("mkdir d; echo a > d/a; chmod 000 d; chmod 300 src")
    assert status == 0
    assert (tree / "d/a").read_text() == "a\n"
    assert (tree / "src/api.txt").read_text() == "nothing yet\n"
    assert stat.S_IMODE((tree / "src").stat().st_mode) == 0o755


def test_a_file_left_unreadable_comes_back_readable(run: Run, tree: Path) -> None:
    run("echo secret > f; chmod 000 f; chmod 000 README.md")
    assert (tree / "f").read_text() == "secret\n"
    assert stat.S_IMODE((tree / "f").stat().st_mode) == 0o644
    assert (tree / "README.md").read_text() == "# demo\n"


def test_a_setuid_file_comes_back_as_a_plain_executable(run: Run, tree: Path) -> None:
    run("echo x > s; chmod 4755 s; chmod 2644 README.md; echo y >> README.md")
    assert stat.S_IMODE((tree / "s").stat().st_mode) == 0o755
    assert stat.S_IMODE((tree / "README.md").stat().st_mode) == 0o644


@pytest.mark.parametrize(
    "name", ["x,readonly=false", "x,source=/etc", "a/b", "..", ".", "", "a b", 'q"x', "n\nl"]
)
def test_a_file_name_that_could_inject_a_mount_option_is_refused(
    run: Run, tmp_path: Path, name: str
) -> None:
    source = tmp_path / "brief.md"
    source.write_text("x")
    with pytest.raises(ValueError, match="not a file name"):
        run("true", files={name: source})


@pytest.mark.parametrize("name", ["a,b", 'a"b', "a\nb"])
def test_a_mount_source_that_could_inject_a_mount_option_is_refused(
    run: Run, tmp_path: Path, name: str
) -> None:
    source = tmp_path / name
    source.write_text("x")
    with pytest.raises(SandboxError, match="cannot mount"):
        run("true", files={"brief.md": source})
    odd = tmp_path / f"out{name}"
    odd.mkdir()
    with pytest.raises(SandboxError, match="cannot mount"):
        run("true", out=odd)


def test_an_image_name_that_is_an_option_is_refused() -> None:
    with pytest.raises(ValueError, match="not an image name"):
        DockerSandbox("--privileged")


def test_the_controller_running_as_root_is_refused(
    run: Run, monkeypatch: pytest.MonkeyPatch, tree: Path
) -> None:
    monkeypatch.setattr("relay_controller.container._host_ids", lambda: (0, 0))
    before = snapshot(tree)
    with pytest.raises(SandboxError, match="root"):
        run("echo edited > README.md")
    assert snapshot(tree) == before


def test_a_copy_with_too_many_entries_is_refused(run: Run, tree: Path, docker_image: str) -> None:
    before = snapshot(tree)
    limited = DockerSandbox(docker_image, max_entries=30)
    script = "mkdir many; cd many; i=0; while [ $i -lt 100 ]; do : > f$i; i=$((i+1)); done"
    with pytest.raises(RefusedError, match="entries"):
        run(script, sandbox=limited)
    assert snapshot(tree) == before


def test_a_copy_that_grew_too_large_is_refused(run: Run, tree: Path, docker_image: str) -> None:
    before = snapshot(tree)
    limited = DockerSandbox(docker_image, max_bytes=1 << 20)
    with pytest.raises(RefusedError, match="bytes"):
        run("head -c 3000000 /dev/zero > big", sandbox=limited)
    assert snapshot(tree) == before


def test_an_out_directory_that_grew_too_large_is_refused(
    run: Run, tree: Path, docker_image: str
) -> None:
    before = snapshot(tree)
    limited = DockerSandbox(docker_image, max_bytes=1 << 20, max_entries=50)
    with pytest.raises(RefusedError, match="out"):
        run("echo edited > README.md; head -c 3000000 /dev/zero > /relay/out/big", sandbox=limited)
    assert snapshot(tree) == before
    script = "i=0; while [ $i -lt 80 ]; do : > /relay/out/f$i; i=$((i+1)); done"
    with pytest.raises(RefusedError, match="out"):
        run(script, sandbox=limited)


def test_a_flood_of_output_is_cut_and_the_container_still_finishes(
    run: Run, docker_image: str
) -> None:
    limited = DockerSandbox(docker_image, max_log_bytes=1000)
    status, log = run("yes | head -c 5000000; echo done >&2", sandbox=limited)
    assert status == 0
    assert log.startswith("y\ny\n")
    assert len(log) < 1200
    assert log.endswith("[relay: log cut after 1000 bytes]\n")


def test_a_log_within_the_limit_is_whole(run: Run, docker_image: str) -> None:
    limited = DockerSandbox(docker_image, max_log_bytes=1000)
    assert run("echo short", sandbox=limited) == (0, "short\n")


def reach(code: str, container: str) -> str:
    return docker("exec", container, "python", "-c", code).strip()


def forwarder_bridge_address() -> str:
    def find() -> str:
        name = first("--filter", "name=relay-fwd-")
        if not name:
            return ""
        shape = '{{(index .NetworkSettings.Networks "bridge").IPAddress}}'
        return docker("inspect", "--format", shape, name, check=False).strip()

    return wait_for(find)


def test_the_forwarder_is_not_reachable_from_the_default_bridge(
    run: Run, docker_image: str, listeners: tuple[int, int]
) -> None:
    thread = running(run, listeners[0])
    box = wait_for(lambda: first("--filter", "name=relay-run-"))
    try:
        address = forwarder_bridge_address()
        probe = docker("run", "--rm", docker_image, "python", "-c", connect(address, listeners[0]))
        assert probe.strip() == "closed"
    finally:
        docker("kill", box, check=False)
        thread.join(60)


def test_what_the_internal_network_leaves_reachable(
    run: Run, capsys: pytest.CaptureFixture[str], listeners: tuple[int, int]
) -> None:
    wildcard = serving("0.0.0.0", b"wildcard")
    thread = running(run, listeners[0])
    box = wait_for(lambda: first("--filter", "name=relay-run-"))
    try:
        network = first("--filter", "name=relay-net-", kind="network")
        shape = "{{(index .IPAM.Config 0).Gateway}}"
        internal = docker("network", "inspect", network, "--format", shape).strip()
        bridge = docker("network", "inspect", "bridge", "--format", shape).strip()
        port, gateway = wildcard.server_port, listeners[0]
        probes = {
            f"wildcard listener via the internal gateway {internal}:{port}": (internal, port),
            f"wildcard listener via the bridge gateway {bridge}:{port}": (bridge, port),
            f"gateway listener via the internal gateway {internal}:{gateway}": (internal, gateway),
            f"gateway listener via the bridge gateway {bridge}:{gateway}": (bridge, gateway),
        }
        seen = {label: reach(connect(*target), box) for label, target in probes.items()}
        lookup = (
            "import socket\n"
            "try:\n"
            "    print('resolved', socket.gethostbyname('example.com'))\n"
            "except OSError:\n"
            "    print('closed')\n"
        )
        seen["dns lookup of example.com"] = reach(lookup, box)
    finally:
        docker("kill", box, check=False)
        thread.join(60)
        stop(wildcard)
    with capsys.disabled():
        print(f"\nsandbox reach on {sys.platform}:")
        for label, state in seen.items():
            print(f"  {label}: {state}")
    if sys.platform == "darwin":
        assert set(seen.values()) == {"closed"}
