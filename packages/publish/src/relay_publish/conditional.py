"""Remember GET responses by ETag so a repeated read can be answered with a 304."""

from collections import OrderedDict
from dataclasses import dataclass

import httpx2

MAX_ENTRIES = 256
MAX_BYTES = 8 * 1024 * 1024
MAX_BODY_BYTES = 1024 * 1024
_KEPT = ("content-type", "link")


@dataclass(frozen=True)
class Remembered:
    etag: str
    content: bytes
    headers: tuple[tuple[str, str], ...]


class ConditionalCache:
    """The last 200 response with an ETag for each URL.

    The oldest are dropped past `limit` entries or `max_bytes` of bodies; a body over
    `max_body` is not kept.
    """

    def __init__(
        self,
        limit: int = MAX_ENTRIES,
        max_bytes: int = MAX_BYTES,
        max_body: int = MAX_BODY_BYTES,
    ) -> None:
        self._limit = limit
        self._max_bytes = max_bytes
        self._max_body = max_body
        self._bytes = 0
        self._entries: OrderedDict[str, Remembered] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def etag(self, url: str) -> str | None:
        held = self._entries.get(url)
        return held.etag if held else None

    def remember(self, url: str, response: httpx2.Response) -> None:
        etag = response.headers.get("ETag")
        if response.status_code != 200 or not etag:
            return
        self._drop(url)
        if len(response.content) > self._max_body:
            return
        kept = tuple((name, response.headers[name]) for name in _KEPT if name in response.headers)
        self._entries[url] = Remembered(etag, response.content, kept)
        self._bytes += len(response.content)
        while len(self._entries) > self._limit or self._bytes > self._max_bytes:
            self._drop(next(iter(self._entries)))

    def _drop(self, url: str) -> None:
        held = self._entries.pop(url, None)
        if held is not None:
            self._bytes -= len(held.content)

    def replay(self, url: str, request: httpx2.Request) -> httpx2.Response | None:
        """The remembered response for `url`, as a 200 the caller can read as if it were new."""
        held = self._entries.get(url)
        if held is None:
            return None
        self._entries.move_to_end(url)
        headers = [*held.headers, ("etag", held.etag)]
        return httpx2.Response(200, headers=headers, content=held.content, request=request)

    def forget(self, prefix: str) -> None:
        for url in [url for url in self._entries if url.startswith(prefix)]:
            self._drop(url)
