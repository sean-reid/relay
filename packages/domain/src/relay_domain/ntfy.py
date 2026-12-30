"""ntfy's request, reply and settings rules, with no I/O: what to publish, and what its answer means."""

import json
import re
import secrets
from urllib.parse import urlsplit

from relay_domain.commandline import relay_command
from relay_domain.phone import MAX_REPLY, Notice, UndeliveredError, retry_after_seconds

NTFY = "https://ntfy.sh"
MAX_TITLE_BYTES = 1024
MAX_MESSAGE_BYTES = 4096
MAX_URL = 512
URGENT_PRIORITY = 4
DEFAULT_PRIORITY = 3
TOPIC_VARIABLE = "RELAY_NTFY_TOPIC"
URL_VARIABLE = "RELAY_NTFY_URL"
TOKEN_VARIABLE = "RELAY_NTFY_TOKEN"
TOPIC_BYTES = 16
_TOPIC = re.compile(r"[A-Za-z0-9_-]{22,64}")
_TOKEN = re.compile(r"[\x21-\x7e]{1,256}")


def new_topic() -> str:
    return secrets.token_urlsafe(TOPIC_BYTES)


def checked_topic(topic: str) -> str:
    """`topic`, or `ValueError`. Anyone who has its name reads it, so it must be hard to guess."""
    if _TOPIC.fullmatch(topic) is None:
        raise ValueError(
            f"{TOPIC_VARIABLE} is 22 to 64 characters of A-Z, a-z, 0-9, - and _; "
            f"generate one with `{relay_command('notify ntfy')} --new`"
        )
    return topic


def checked_url(url: str) -> str:
    """The server's root without its trailing slash, or `ValueError`."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018
    except ValueError:
        host = None
    plain = host is not None and not (parts.username or parts.password)
    if not plain or parts.query or parts.fragment or any(c.isspace() for c in url):
        raise ValueError(f"{URL_VARIABLE} is the address of a server, such as {NTFY}")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and host in ("localhost", "127.0.0.1")
    ):
        raise ValueError(f"{URL_VARIABLE} must be https, or http to localhost or 127.0.0.1")
    return url.rstrip("/")


def checked_token(token: str) -> str:
    if _TOKEN.fullmatch(token) is None:
        raise ValueError(f"{TOKEN_VARIABLE} is printable ASCII with no spaces")
    return token


def check_limits(notice: Notice) -> None:
    """Raises `UndeliveredError` (permanent) when ntfy would not take the notice for its size."""
    if (
        not notice.body
        or len(notice.title.encode()) > MAX_TITLE_BYTES
        or len(notice.body.encode()) > MAX_MESSAGE_BYTES
        or len(notice.link or "") > MAX_URL
    ):
        raise UndeliveredError("the message is outside ntfy's limits", permanent=True)


def publication(topic: str, notice: Notice) -> bytes:
    """The JSON to post to the server's root for `notice`. Its options are never sent: their
    labels are task text, and a topic is readable by anyone who has its name."""
    check_limits(notice)
    fields: dict[str, object] = {
        "topic": topic,
        "title": notice.title,
        "message": notice.body,
        "priority": URGENT_PRIORITY if notice.urgent else DEFAULT_PRIORITY,
    }
    if notice.link is not None:
        fields["click"] = notice.link
    return json.dumps(fields, ensure_ascii=False).encode()


def judge(status: int, body: bytes, retry_after: str | None = None) -> None:
    """Returns when the reply is an acceptance, else raises `UndeliveredError`."""
    if status == 200:
        if accepted(body):
            return
        raise UndeliveredError("ntfy sent a reply that is not an acceptance")
    if status in (408, 429) or status >= 500:
        raise UndeliveredError(
            f"ntfy could not take the message ({status})",
            retry_after=retry_after_seconds(retry_after),
        )
    if 400 <= status < 500:
        raise UndeliveredError(f"ntfy refused the message ({status})", permanent=True)
    raise UndeliveredError(f"ntfy answered with {status}", permanent=True)


def accepted(body: bytes) -> bool:
    """Whether the reply is the message ntfy says it published."""
    if len(body) > MAX_REPLY:
        return False
    try:
        reply = json.loads(body)
    except ValueError:
        return False
    return isinstance(reply, dict) and isinstance(reply.get("id"), str) and bool(reply["id"])
