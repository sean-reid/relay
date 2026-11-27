"""Relay byte streams between a TCP port on loopback and a unix socket, in either direction.

Standard library only: the sandbox image carries nothing of relay, so this file's source is
run there with `python -c`. Streams pass as they arrive. Either side ending closes both, so a
client that half-closes loses its response.
"""

import asyncio
import contextlib
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

Connect = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

MAX_CONNECTIONS = 16
SLOT_SECONDS = 5.0
START_SECONDS = 30


class RelayStoppedError(RuntimeError):
    pass


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass


async def _relay(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    connect: Connect,
    slots: asyncio.Semaphore,
    wait: float,
) -> None:
    try:
        await asyncio.wait_for(slots.acquire(), wait)
    except TimeoutError:
        writer.close()
        return
    try:
        await _serve_one(reader, writer, connect)
    finally:
        slots.release()


async def _serve_one(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, connect: Connect
) -> None:
    try:
        upstream_reader, upstream_writer = await connect()
    except OSError:
        writer.close()
        return
    tasks = [
        asyncio.ensure_future(_pump(reader, upstream_writer)),
        asyncio.ensure_future(_pump(upstream_reader, writer)),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        writer.close()
        upstream_writer.close()
        await asyncio.gather(*tasks, return_exceptions=True)


def _to_unix(path: str) -> Connect:
    return lambda: asyncio.open_unix_connection(path)


def _to_tcp(host: str, port: int) -> Connect:
    return lambda: asyncio.open_connection(host, port)


async def tcp_to_unix(port: int, path: str) -> None:
    """Listen on 127.0.0.1:`port` and relay each connection to the unix socket at `path`.

    Prints "ready" once a connection to the socket has been made and closed; exits with
    status 1 and one line on stdout when it cannot be.
    """
    connect = _to_unix(path)
    slots = asyncio.Semaphore(MAX_CONNECTIONS)
    try:
        _, probe = await connect()
    except OSError:
        print("the holder cannot reach the gateway socket through the mount", flush=True)
        sys.exit(1)
    probe.close()
    server = await asyncio.start_server(
        lambda r, w: _relay(r, w, connect, slots, SLOT_SECONDS), "127.0.0.1", port
    )
    print("ready", flush=True)
    await server.serve_forever()


class Relay:
    """The running host relay. `check` raises once its serving loop has stopped."""

    def __init__(self) -> None:
        self.stopped: list[str] = []

    def check(self) -> None:
        if self.stopped:
            raise RelayStoppedError(f"the gateway relay stopped: {self.stopped[0]}")


@contextlib.contextmanager
def unix_to_tcp(
    path: Path,
    host: str,
    port: int,
    *,
    limit: int = MAX_CONNECTIONS,
    wait: float = SLOT_SECONDS,
) -> Iterator[Relay]:
    """Listen on the unix socket at `path` and relay each connection to `host`:`port`.

    At most `limit` connections are relayed at once; one that waits `wait` seconds for a slot
    is closed. Runs on its own thread; the socket is gone when the block exits.
    """
    loop = asyncio.new_event_loop()
    started = threading.Event()
    relay = Relay()
    failure: list[BaseException] = []
    stopping = asyncio.Event()
    connect = _to_tcp(host, port)

    async def serve() -> None:
        slots = asyncio.Semaphore(limit)
        try:
            server = await asyncio.start_unix_server(
                lambda r, w: _relay(r, w, connect, slots, wait), str(path)
            )
        except OSError as error:
            failure.append(error)
            return
        finally:
            started.set()
        listening = asyncio.ensure_future(server.serve_forever())
        asked = asyncio.ensure_future(stopping.wait())
        await asyncio.wait({listening, asked}, return_when=asyncio.FIRST_COMPLETED)
        if not stopping.is_set():
            relay.stopped.append("the listener closed")
        listening.cancel()
        asked.cancel()
        server.close()
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()

    def run() -> None:
        try:
            loop.run_until_complete(serve())
        except BaseException as error:
            relay.stopped.append(f"{type(error).__name__}: {error}")
            started.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        if not started.wait(START_SECONDS):
            raise RelayStoppedError("the gateway relay did not start")
        if failure:
            raise failure[0]
        yield relay
    finally:
        if not loop.is_closed():
            loop.call_soon_threadsafe(stopping.set)
        thread.join(START_SECONDS)
        if not thread.is_alive():
            loop.close()
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(tcp_to_unix(int(sys.argv[1]), sys.argv[2]))
