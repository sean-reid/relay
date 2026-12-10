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


def cname_of(
    host: str, resolve: Resolve = socket.gethostbyname_ex, seconds: float = SECONDS
) -> str | Unread:
    """The name `host` resolves through: `host` itself when it has no CNAME, and "" when the name
    does not exist. An Unread says the lookup did not finish."""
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
    return canonical(answer["found"][0])


def points_at(found: str | Unread | None, target: str) -> bool:
    return isinstance(found, str) and found != "" and canonical(found) == canonical(target)
