"""A way for a sandbox to reach one host port and nothing else.

Two modes. `socket`, the default on Linux, gives the sandbox no network: a host relay
listens on a unix socket in a private directory, and a holder container mounts that
directory and listens on loopback in a network namespace the sandbox joins. `internal`, the
default elsewhere, puts the sandbox on an internal network with a forwarder container that
sits on that network and on the default bridge and relays a single port to the host.
"""

import contextlib
import os
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from relay_controller import relay_pipe
from relay_controller.dockerio import SandboxError, docker, remove
from relay_controller.sandbox_labels import label_options
from relay_domain.acceptance import UNMOUNTABLE

MODE_ENV = "RELAY_SANDBOX_NET"
MODES = ("socket", "internal")
SOCKET_DIR = "/relay/sock"
SOCKET_NAME = "gateway.sock"
LOOPBACK = "127.0.0.1"

ALIAS = "relay-gateway"
HOST = "host.docker.internal"
UNPRIVILEGED = "65534:65534"

FORWARDER = """
import asyncio, socket, sys
port = int(sys.argv[1])
async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.close()
async def handle(reader, writer):
    try:
        upstream = await asyncio.open_connection(sys.argv[2], port)
    except OSError:
        writer.close()
        return
    await asyncio.gather(pipe(reader, upstream[1]), pipe(upstream[0], writer))
    writer.close()
    upstream[1].close()
async def main():
    server = await asyncio.start_server(handle, socket.gethostbyname(sys.argv[3]), port)
    print("ready", flush=True)
    await server.serve_forever()
asyncio.run(main())
"""


class Gateway(NamedTuple):
    network: str
    url: str


def _docker_desktop() -> bool:
    return "Docker Desktop" in docker("info", "--format", "{{.OperatingSystem}}")


def mode() -> str:
    """The network mode: `RELAY_SANDBOX_NET` when set, else socket on a Linux engine."""
    can_socket = sys.platform == "linux" and not _docker_desktop()
    wanted = os.environ.get(MODE_ENV, "")
    if not wanted:
        return "socket" if can_socket else "internal"
    if wanted not in MODES:
        raise SandboxError(f"{MODE_ENV}={wanted!r} is not one of {', '.join(MODES)}")
    if wanted == "socket" and not can_socket:
        raise SandboxError(
            f"{MODE_ENV}=socket needs Linux with a native Docker engine; "
            "unix sockets on bind mounts do not work on Docker Desktop"
        )
    if wanted == "internal" and can_socket:
        _warn_exposed()
    return wanted


_warned = False


def _warn_exposed() -> None:
    global _warned
    if not _warned:
        _warned = True
        print(
            f"warning: {MODE_ENV}=internal on a native Linux engine leaves host services on "
            "0.0.0.0 reachable from the sandbox through the network's gateway address",
            file=sys.stderr,
        )


def bind_address() -> str:
    """The host address a gateway service listens on so the sandbox's path reaches it, no wider.

    The socket relay and Docker Desktop reach the host's loopback; with the internal network
    on Linux the bridge's own address is the one the forwarder's host-gateway name resolves to.
    """
    if mode() == "socket" or _docker_desktop():
        return LOOPBACK
    found = docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
    return found.strip()


def _ready(forwarder: str) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if "ready" in docker("logs", forwarder, check=False):
            return
        state = docker("inspect", "--format", "{{.State.Running}}", forwarder, check=False)
        if state.strip() != "true":
            lines = docker("logs", forwarder, check=False).strip().splitlines()
            detail = f": {lines[-1]}" if lines else ""
            raise SandboxError(f"the gateway forwarder exited before it was ready{detail}")
        time.sleep(0.1)
    raise SandboxError("the gateway forwarder did not become ready")


@contextlib.contextmanager
def gateway(image: str, port: int, labels: Mapping[str, str] | None = None) -> Iterator[Gateway]:
    """The sandbox's path to `port` on the host in the chosen mode, removed on exit."""
    chosen = _socket_gateway if mode() == "socket" else _internal_gateway
    with chosen(image, port, labels) as found:
        yield found


@contextlib.contextmanager
def _socket_gateway(
    image: str, port: int, labels: Mapping[str, str] | None = None
) -> Iterator[Gateway]:
    """A relay on a unix socket in a 0700 directory, and the holder container that serves it
    on loopback at `port`; the sandbox joins the holder's network and mounts nothing."""
    holder = f"relay-hold-{uuid.uuid4().hex[:12]}"
    creating = False
    failure: BaseException | None = None
    with tempfile.TemporaryDirectory(prefix="relay-sock-") as directory:
        os.chmod(directory, 0o700)
        source = str(Path(directory).resolve())
        if UNMOUNTABLE & set(source):
            raise SandboxError(f"cannot mount {source!r}: the path holds a comma, quote or newline")
        try:
            with contextlib.ExitStack() as stack:
                try:
                    relay = stack.enter_context(
                        relay_pipe.unix_to_tcp(Path(source, SOCKET_NAME), LOOPBACK, port)
                    )
                except (relay_pipe.RelayStoppedError, OSError) as error:
                    raise SandboxError(f"the gateway relay did not start: {error}") from error
                creating = True
                docker(
                    "create",
                    *("--name", holder, *label_options(labels), "--network", "none"),
                    *("--user", f"{os.getuid()}:{os.getgid()}"),
                    *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
                    *("--read-only", "--init", "--pids-limit", "64", "--memory", "128m"),
                    *("--mount", f"type=bind,source={source},target={SOCKET_DIR},readonly"),
                    *("--entrypoint", "python", image),
                    *("-c", Path(relay_pipe.__file__).read_text(encoding="utf-8")),
                    str(port),
                    f"{SOCKET_DIR}/{SOCKET_NAME}",
                )
                creating = False
                docker("start", holder)
                _ready(holder)
                yield Gateway(f"container:{holder}", f"http://{LOOPBACK}:{port}")
                try:
                    relay.check()
                except relay_pipe.RelayStoppedError as error:
                    raise SandboxError(str(error)) from error
        except BaseException as error:
            failure = error
            raise
        finally:
            remove(
                "rm", "--force", "--volumes", holder, after=failure, creating=creating, run=docker
            )


@contextlib.contextmanager
def _internal_gateway(
    image: str, port: int, labels: Mapping[str, str] | None = None
) -> Iterator[Gateway]:
    """An internal network plus the forwarder to `port` on the host, removed on exit."""
    tag = uuid.uuid4().hex[:12]
    network, forwarder = f"relay-net-{tag}", f"relay-fwd-{tag}"
    step = ""
    failure: BaseException | None = None
    try:
        step = "network"
        docker("network", "create", "--internal", *label_options(labels), network)
        step = "forwarder"
        docker(
            "create",
            "--name",
            forwarder,
            *label_options(labels),
            "--network",
            network,
            "--network-alias",
            ALIAS,
            "--add-host",
            f"{HOST}:host-gateway",
            "--user",
            UNPRIVILEGED,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--sysctl",
            "net.ipv4.ip_unprivileged_port_start=0",
            "--read-only",
            "--init",
            "--pids-limit",
            "64",
            "--memory",
            "128m",
            "--entrypoint",
            "python",
            image,
            "-c",
            FORWARDER,
            str(port),
            HOST,
            ALIAS,
        )
        step = ""
        docker("network", "connect", "bridge", forwarder)
        docker("start", forwarder)
        _ready(forwarder)
        yield Gateway(network, f"http://{ALIAS}:{port}")
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            remove(
                "rm",
                "--force",
                "--volumes",
                forwarder,
                after=failure,
                creating=step == "forwarder",
                run=docker,
            )
        finally:
            remove("network", "rm", network, after=failure, creating=step == "network", run=docker)
