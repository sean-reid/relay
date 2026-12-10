"""Reads where a host name's CNAME points, with the system resolver and a short time limit."""

import socket
import threading
from collections.abc import Callable
from typing import Any

from relay_cloud.status_read import Unread

SECONDS = 4.0
MISSING = (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME))
Resolve = Callable[[str], tuple[str, list[str], list[str]]]


def canonical(name: str) -> str:
    return name.strip().rstrip(".").lower()


def _ask(
    host: str, resolve: Resolve, seconds: float
) -> tuple[str, list[str], list[str]] | str | Unread:
    """The resolver's answer, "" for a name that does not exist, or an Unread."""
    answer: dict[str, Any] = {}

    def look() -> None:
        try:
            answer["found"] = resolve(host)
        except Exception as error:
            answer["error"] = error

    worker = threading.Thread(target=look, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        return Unread(f"the lookup took longer than {seconds:g} seconds")
    error = answer.get("error")
    if isinstance(error, socket.gaierror) and error.errno in MISSING:
        return ""
    if error is not None:
        return Unread(str(error) or type(error).__name__)
    found: tuple[str, list[str], list[str]] = answer["found"]
    return found


def cname_of(
    host: str,
    target: str = "",
    resolve: Resolve = socket.gethostbyname_ex,
    seconds: float = SECONDS,
) -> str | Unread:
    """The name `host` resolves through: `host` itself when it has no CNAME, and "" when the name
    does not exist. A host with no CNAME whose addresses are the target's (an alias record) reads
    as the target. An Unread says the lookup did not finish."""
    found = _ask(host, resolve, seconds)
    if isinstance(found, (str, Unread)):
        return found
    name = canonical(found[0])
    if name != canonical(host) or not target:
        return name
    there = _ask(target, resolve, seconds)
    if isinstance(there, Unread):
        return there
    if isinstance(there, tuple) and set(found[2]) & set(there[2]):
        return canonical(target)
    return name


def points_at(found: str | Unread | None, target: str) -> bool:
    return isinstance(found, str) and found != "" and canonical(found) == canonical(target)
