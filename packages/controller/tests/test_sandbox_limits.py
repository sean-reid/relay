import resource
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from sandbox_fixtures import (
    Run,
    connect,
    first,
    labelled,
    leftovers,
    running,
    serving,
    snapshot,
    stop,
    wait_for,
)

from relay_controller import relay_pipe, sandbox_net
from relay_controller.container import DockerSandbox, RefusedError, SandboxError
from relay_controller.dockerio import docker
from relay_controller.sandbox_net import ALIAS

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


def test_an_out_directory_with_too_many_bytes_is_refused(
    run: Run, tree: Path, docker_image: str
) -> None:
    before = snapshot(tree)
    limited = DockerSandbox(docker_image, max_bytes=1 << 20)
    with pytest.raises(RefusedError, match="out holds more than 1048576 bytes"):
        run("echo edited > README.md; head -c 3000000 /dev/zero > /relay/out/big", sandbox=limited)
    assert snapshot(tree) == before


def test_an_out_directory_with_too_many_entries_is_refused(
    run: Run, tree: Path, docker_image: str, tmp_path: Path
) -> None:
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    limited = DockerSandbox(docker_image, max_entries=50)
    script = "i=0; while [ $i -lt 80 ]; do : > /relay/out/f$i; i=$((i+1)); done"
    with pytest.raises(RefusedError, match="out holds more than 50 entries"):
        run(script, sandbox=limited, out=fresh)


def test_a_tree_already_over_the_limits_passes_when_left_alone(
    run: Run, tree: Path, docker_image: str
) -> None:
    (tree / "bulk").mkdir()
    for number in range(100):
        (tree / "bulk" / f"f{number}").write_text("x")
    (tree / "big").write_bytes(b"\0" * 3_000_000)
    limited = DockerSandbox(docker_image, max_entries=30, max_bytes=1 << 20)
    status, _ = run("echo edited > README.md", sandbox=limited)
    assert status == 0
    assert (tree / "README.md").read_text() == "edited\n"
    assert (tree / "big").stat().st_size == 3_000_000


def test_growth_is_measured_beyond_what_was_staged(run: Run, tree: Path, docker_image: str) -> None:
    (tree / "bulk").mkdir()
    for number in range(100):
        (tree / "bulk" / f"f{number}").write_text("x")
    before = snapshot(tree)
    limited = DockerSandbox(docker_image, max_entries=30)
    with pytest.raises(RefusedError, match="the copy holds more than 30 entries"):
        run("i=0; while [ $i -lt 60 ]; do : > bulk/n$i; i=$((i+1)); done", sandbox=limited)
    assert snapshot(tree) == before


def test_an_out_directory_left_unreadable_is_opened_and_removable(run: Run, out: Path) -> None:
    run(
        "echo x > /relay/out/f; chmod 000 /relay/out/f; mkdir /relay/out/d; echo y > /relay/out/d/z; chmod 000 /relay/out/d"
    )
    assert (out / "f").read_text() == "x\n"
    assert (out / "d" / "z").read_text() == "y\n"
    shutil.rmtree(out)


def test_a_path_too_long_to_stat_is_refused(run: Run, tree: Path) -> None:
    before = snapshot(tree)
    script = "i=0; while [ $i -lt 3000 ]; do mkdir d && cd d || exit 1; i=$((i+1)); done"
    with pytest.raises(RefusedError, match="cannot be read"):
        run(script)
    assert snapshot(tree) == before


def test_a_container_that_is_still_running_is_never_a_status(
    sandbox: DockerSandbox, tree: Path, out: Path, tmp_path: Path
) -> None:
    errors: list[BaseException] = []

    def go() -> None:
        try:
            sandbox.run(
                ["sleep", "30"],
                tree,
                env={},
                files={},
                out=out,
                gateway_port=None,
                timeout_seconds=120,
                log=tmp_path / "log",
            )
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    box = wait_for(lambda: first("--filter", "name=relay-run-"))
    attach = f"start --attach {box}"
    wait_for(lambda: "attached" if subprocess.run(["pgrep", "-f", attach]).returncode == 0 else "")
    subprocess.run(["pkill", "-9", "-f", attach], check=False)
    thread.join(60)
    assert len(errors) == 1
    assert isinstance(errors[0], SandboxError)
    assert "did not run to the end" in str(errors[0])


@pytest.mark.parametrize("size", [3_000_000, 6_000])
def test_a_log_that_cannot_be_written_stops_the_run_without_blocking(
    size: int, sandbox: DockerSandbox, tree: Path, out: Path, tmp_path: Path
) -> None:
    """A large output fails in a write; one that fits the buffer fails when the log is closed."""
    previous = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    started = time.monotonic()
    log = tmp_path / "log"
    resource.setrlimit(resource.RLIMIT_FSIZE, (4096, hard))
    try:
        with pytest.raises(SandboxError, match="could not write the log"):
            sandbox.run(
                ["sh", "-c", f"yes | head -c {size}"],
                tree,
                env={},
                files={},
                out=out,
                gateway_port=None,
                timeout_seconds=120,
                log=log,
            )
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, previous)
    assert time.monotonic() - started < 60


def test_a_log_that_cannot_be_opened_stops_the_run(
    sandbox: DockerSandbox, tree: Path, out: Path, tmp_path: Path
) -> None:
    for log in (tmp_path / "missing" / "log", tmp_path):
        with pytest.raises(SandboxError, match="could not write the log"):
            sandbox.run(
                ["true"],
                tree,
                env={},
                files={},
                out=out,
                gateway_port=None,
                timeout_seconds=60,
                log=log,
            )


def test_the_pre_flight_container_has_no_network_and_leaves_nothing(
    sandbox: DockerSandbox, tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def recording(*args: str, **options: object) -> str:
        calls.append(args)
        return docker(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr("relay_controller.container.docker", recording)
    assert sandbox.runnable("sh", tree)
    assert not sandbox.runnable("no-such-program", tree)
    creates = [call for call in calls if call[0] == "create"]
    assert len(creates) == 2
    for call in creates:
        assert call[call.index("--network") + 1] == "none"
    assert leftovers() == []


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


LOOKUP = (
    "import socket\n"
    "try:\n"
    "    print('resolved', socket.gethostbyname('example.com'))\n"
    "except OSError:\n"
    "    print('closed')\n"
)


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
    run: Run, docker_image: str, listeners: tuple[int, int], net_mode: str
) -> None:
    if net_mode != "internal":
        pytest.skip("only the internal network has a forwarder container")
    thread = running(run, listeners[0])
    box = wait_for(lambda: first("--filter", "name=relay-run-"))
    try:
        address = forwarder_bridge_address()
        probe = docker("run", "--rm", docker_image, "python", "-c", connect(address, listeners[0]))
        assert probe.strip() == "closed"
    finally:
        docker("kill", box, check=False)
        thread.join(60)


def test_a_host_listener_on_every_interface_is_unreachable_from_the_sandbox(
    run: Run, listeners: tuple[int, int], net_mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    wildcard = serving("0.0.0.0", b"wildcard")
    thread = running(run, listeners[0])
    box = wait_for(lambda: first("--filter", "name=relay-run-"))
    try:
        shape = "{{(index .IPAM.Config 0).Gateway}}"
        docker0 = docker("network", "inspect", "bridge", "--format", shape).strip()
        port, gateway = wildcard.server_port, listeners[0]
        addresses = {"docker0": docker0, "host.docker.internal": "host.docker.internal"}
        if net_mode == "internal":
            network = first("--filter", "name=relay-net-", kind="network")
            addresses["the internal gateway"] = docker(
                "network", "inspect", network, "--format", shape
            ).strip()
        wildcard_probes = {
            f"wildcard listener via {name} {address}:{port}": (address, port)
            for name, address in addresses.items()
        }
        seen = {label: reach(connect(*target), box) for label, target in wildcard_probes.items()}
        for name, address in addresses.items():
            seen[f"gateway listener via {name} {address}:{gateway}"] = reach(
                connect(address, gateway), box
            )
        through = "127.0.0.1" if net_mode == "socket" else ALIAS
        through_gateway = reach(connect(through, gateway), box)
        seen["dns lookup of example.com"] = reach(LOOKUP, box)
    finally:
        docker("kill", box, check=False)
        thread.join(60)
        stop(wildcard)
    with capsys.disabled():
        print(f"\nsandbox reach on {sys.platform} in {net_mode} mode:")
        for label, state in {**seen, "gateway through the relay": through_gateway}.items():
            print(f"  {label}: {state}")
    assert through_gateway == "open"
    if net_mode == "socket" or sys.platform == "darwin":
        assert set(seen.values()) == {"closed"}


def test_a_holder_that_cannot_reach_the_socket_fails_its_readiness_with_that_reason(
    docker_image: str, tmp_path: Path
) -> None:
    name = f"relay-hold-unreachable-{uuid.uuid4().hex[:8]}"
    source = Path(relay_pipe.__file__).read_text(encoding="utf-8")
    try:
        docker(
            "create",
            *("--name", name, *labelled(), "--network", "none"),
            *("--entrypoint", "python", docker_image),
            *("-c", source, "8123", "/tmp/no-such.sock"),
        )
        docker("start", name)
        with pytest.raises(SandboxError, match="cannot reach the gateway socket"):
            sandbox_net._ready(name)
    finally:
        docker("rm", "--force", name, check=False)
