"""A network that reaches one host port and nothing else.

Sandboxes join an internal network, which has no route out. A forwarder container sits on
that network and on the default bridge and relays a single port to the host.
"""

import contextlib
import time
import uuid
from collections.abc import Iterator
from typing import NamedTuple

from relay_controller.dockerio import SandboxError, docker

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


def bind_address() -> str:
    """The host address a gateway service listens on so the forwarder reaches it, no wider.

    Docker Desktop proxies the host's loopback; on Linux the bridge's own address is the
    one the forwarder's host-gateway name resolves to.
    """
    if "Docker Desktop" in docker("info", "--format", "{{.OperatingSystem}}"):
        return "127.0.0.1"
    found = docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
    return found.strip()


def _ready(forwarder: str) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if "ready" in docker("logs", forwarder, check=False):
            return
        state = docker("inspect", "--format", "{{.State.Running}}", forwarder, check=False)
        if state.strip() != "true":
            raise SandboxError("the gateway forwarder exited before it was ready")
        time.sleep(0.1)
    raise SandboxError("the gateway forwarder did not become ready")


@contextlib.contextmanager
def gateway(image: str, port: int) -> Iterator[Gateway]:
    """An internal network plus the forwarder to `port` on the host, removed on exit."""
    tag = uuid.uuid4().hex[:12]
    network, forwarder = f"relay-net-{tag}", f"relay-fwd-{tag}"
    try:
        docker("network", "create", "--internal", "--label", "relay.sandbox=1", network)
        docker(
            "create",
            "--name",
            forwarder,
            "--label",
            "relay.sandbox=1",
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
        docker("network", "connect", "bridge", forwarder)
        docker("start", forwarder)
        _ready(forwarder)
        yield Gateway(network, f"http://{ALIAS}:{port}")
    finally:
        docker("rm", "--force", "--volumes", forwarder, check=False)
        docker("network", "rm", network, check=False)
