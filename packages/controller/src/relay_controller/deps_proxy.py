"""A forward proxy that tunnels TLS to an exact list of hosts and nothing else.

It runs in the controller's process, and the fetch container reaches it through the sandbox's
gateway. It answers CONNECT for `host:port` only when the host is in the list and the port is
the one allowed, resolves the name itself, refuses the tunnel when any answer is not a global
unicast address, and connects to an address it checked. Bytes, time and connections are capped.
"""

import asyncio
import contextlib
import ipaddress
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

HEAD_BYTES = 8192
HEAD_SECONDS = 10.0
CONNECT_SECONDS = 15.0
IDLE_SECONDS = 120.0
MAX_CONNECTIONS = 16
START_SECONDS = 30.0
REQUEST = re.compile(rb"CONNECT ([^\s]+) HTTP/1\.[01]\r\n")
TRANSITIONAL = tuple(
    ipaddress.ip_network(n) for n in ("2002::/16", "2001::/32", "64:ff9b::/96", "64:ff9b:1::/48")
)

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolve = Callable[[str, int], Awaitable[list[str]]]


def is_public(address: Address) -> bool:
    """Whether `address` is a global unicast address: not loopback, private, link-local,
    multicast, reserved, unspecified, shared, or an IPv6 form that embeds an IPv4 address."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return is_public(address.ipv4_mapped)
        if any(address in net for net in TRANSITIONAL):
            return False
    return address.is_global and not (
        address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or address.is_loopback
        or address.is_link_local
        or address.is_private
    )


async def system_resolve(host: str, port: int) -> list[str]:
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=1)
    return list(dict.fromkeys(str(item[4][0]).split("%")[0] for item in found))


class NotPublicError(OSError):
    """A name resolved to an address a tunnel may not reach."""


@dataclass(frozen=True)
class Egress:
    """Where a tunnel may go. `resolve` and `permit` are the test seam: a stand-in index on this
    machine is reachable only by naming a resolver and a check that accept it."""

    hosts: tuple[str, ...]
    port: int = 443
    resolve: Resolve = system_resolve
    permit: Callable[[Address], bool] = is_public
    max_bytes: int = 2 << 30
    max_seconds: float = 900.0
    idle_seconds: float = IDLE_SECONDS
    extra_env: dict[str, str] = field(default_factory=dict)
    files: dict[str, Path] = field(default_factory=dict)


@dataclass
class Tally:
    """What the proxy did: the hosts it tunnelled to, the requests it refused, the connections that
    failed, the bytes moved."""

    tunnelled: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    bytes: int = 0
    stopped: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Running:
    port: int
    tally: Tally


class _Tunnel:
    def __init__(self, egress: Egress, tally: Tally) -> None:
        self.egress = egress
        self.tally = tally
        self.deadline = time.monotonic() + egress.max_seconds
        self.slots = asyncio.Semaphore(MAX_CONNECTIONS)
        self.allowed = {host.lower() for host in egress.hosts}

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if self.slots.locked():
                return
            async with self.slots:
                await self._serve(reader, writer)
        except (OSError, asyncio.IncompleteReadError, TimeoutError):
            pass
        finally:
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_SECONDS)
        if len(head) > HEAD_BYTES:
            return await self._refuse(writer, "a request head over the limit", b"431 Too Large")
        target = REQUEST.match(head)
        if target is None:
            return await self._refuse(writer, "a request that is not CONNECT", b"405 Not Allowed")
        host, _, port = target.group(1).decode("latin-1").rpartition(":")
        if host.lower() not in self.allowed or port != str(self.egress.port):
            return await self._refuse(writer, f"{host}:{port}", b"403 Forbidden")
        try:
            upstream = await self._connect(host)
        except NotPublicError as error:
            return await self._refuse(writer, f"{host}: {error}", b"502 Bad Gateway")
        except OSError as error:
            self.tally.failed.append(f"{host}: {error}")
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            return None
        self.tally.tunnelled.append(host)
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await self._pipe(reader, writer, upstream)
        finally:
            upstream[1].close()

    async def _refuse(self, writer: asyncio.StreamWriter, what: str, status: bytes) -> None:
        self.tally.refused.append(what)
        writer.write(b"HTTP/1.1 " + status + b"\r\nConnection: close\r\n\r\n")
        with contextlib.suppress(OSError):
            await writer.drain()

    async def _connect(self, host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        port = self.egress.port
        answers = await asyncio.wait_for(self.egress.resolve(host, port), CONNECT_SECONDS)
        if not answers:
            raise OSError("the name does not resolve")
        parsed = [ipaddress.ip_address(item) for item in answers]
        bad = [str(a) for a in parsed if not self.egress.permit(a)]
        if bad:
            raise NotPublicError(f"resolves to an address that is not public: {bad[0]}")
        last: OSError = OSError("no address answered")
        for address in parsed:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(str(address), port), CONNECT_SECONDS
                )
            except (OSError, TimeoutError) as error:
                last = error if isinstance(error, OSError) else OSError("connect timed out")
        raise last

    async def _pipe(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    ) -> None:
        tasks = [
            asyncio.ensure_future(self._pump(reader, upstream[1])),
            asyncio.ensure_future(self._pump(upstream[0], writer)),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _pump(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            while True:
                left = self.deadline - time.monotonic()
                if left <= 0:
                    self.tally.stopped.append("time")
                    return
                data = await asyncio.wait_for(
                    source.read(65536), min(left, self.egress.idle_seconds)
                )
                if not data:
                    return
                self.tally.bytes += len(data)
                if self.tally.bytes > self.egress.max_bytes:
                    self.tally.stopped.append("bytes")
                    return
                sink.write(data)
                await sink.drain()
        except (OSError, TimeoutError):
            if time.monotonic() >= self.deadline:
                self.tally.stopped.append("time")


@contextlib.contextmanager
def serve(egress: Egress, host: str) -> Iterator[Running]:
    """Listen on `host` at a free port until the block exits."""
    loop = asyncio.new_event_loop()
    started = threading.Event()
    stopping = asyncio.Event()
    tally = Tally()
    box: list[object] = []

    async def main() -> None:
        tunnel = _Tunnel(egress, tally)
        try:
            server = await asyncio.start_server(tunnel.handle, host, 0)
            box.append(server.sockets[0].getsockname()[1])
        except OSError as error:
            box.append(error)
            return
        finally:
            started.set()
        await stopping.wait()
        server.close()
        pending = asyncio.all_tasks() - {asyncio.current_task()}
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    def run() -> None:
        try:
            loop.run_until_complete(main())
        except BaseException as error:
            box.append(error)
            started.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        if not started.wait(START_SECONDS) or not box or not isinstance(box[0], int):
            raise OSError(f"the dependency proxy did not start: {box[0] if box else 'no answer'}")
        yield Running(box[0], tally)
    finally:
        loop.call_soon_threadsafe(stopping.set)
        thread.join(START_SECONDS)
        if not thread.is_alive():
            loop.close()
