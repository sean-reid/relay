"""Relay byte streams between a TCP port on loopback and a unix socket, in either direction.

Standard library only: the sandbox image carries nothing of relay, so this file's source is
run there with `python -c`. Streams pass as they arrive and either side closing closes both.
"""

import asyncio
import contextlib
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

Connect = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass


async def _relay(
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
    """Listen on 127.0.0.1:`port` and relay each connection to the unix socket at `path`."""
    connect = _to_unix(path)
    server = await asyncio.start_server(lambda r, w: _relay(r, w, connect), "127.0.0.1", port)
    print("ready", flush=True)
    await server.serve_forever()


@contextlib.contextmanager
def unix_to_tcp(path: Path, host: str, port: int) -> Iterator[None]:
    """Listen on the unix socket at `path` and relay each connection to `host`:`port`.

    Runs on its own thread; the socket is gone when the block exits.
    """
    loop = asyncio.new_event_loop()
    started = threading.Event()
    failure: list[BaseException] = []
    stopping = asyncio.Event()
    connect = _to_tcp(host, port)

    async def serve() -> None:
        try:
            server = await asyncio.start_unix_server(lambda r, w: _relay(r, w, connect), str(path))
        except OSError as error:
            failure.append(error)
            return
        finally:
            started.set()
        await stopping.wait()
        server.close()
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()

    thread = threading.Thread(target=lambda: loop.run_until_complete(serve()), daemon=True)
    thread.start()
    started.wait(30)
    try:
        if failure:
            raise failure[0]
        yield
    finally:
        loop.call_soon_threadsafe(stopping.set)
        thread.join(30)
        loop.close()
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        asyncio.run(tcp_to_unix(int(sys.argv[1]), sys.argv[2]))
    except KeyboardInterrupt:
        pass
