"""Remember GET responses by ETag so a repeated read can be answered with a 304."""

from collections import OrderedDict
from dataclasses import dataclass

import httpx2

MAX_ENTRIES = 256
_KEPT = ("content-type", "link")


@dataclass(frozen=True)
class Remembered:
    etag: str
    content: bytes
    headers: tuple[tuple[str, str], ...]


class ConditionalCache:
    """The last 200 response with an ETag for each URL, oldest dropped past `limit` entries."""

    def __init__(self, limit: int = MAX_ENTRIES) -> None:
        self._limit = limit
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
        kept = tuple((name, response.headers[name]) for name in _KEPT if name in response.headers)
        self._entries[url] = Remembered(etag, response.content, kept)
        self._entries.move_to_end(url)
        while len(self._entries) > self._limit:
            self._entries.popitem(last=False)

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
            del self._entries[url]
