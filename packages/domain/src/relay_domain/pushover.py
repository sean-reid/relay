"""Pushover's request and reply rules, pure: what to post, and what its answer means."""

import html
import ipaddress
import json
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

PUSHOVER = "https://api.pushover.net"
ENDPOINT = "/1/messages.json"
LINK_TITLE = "Open in relay"
MAX_TITLE = 250
MAX_BODY = 1024
MAX_URL = 512
MAX_OPTIONS = 4
MAX_REPLY = 65536
MIN_RETRY_AFTER = 1
MAX_RETRY_AFTER = 3600


@dataclass(frozen=True)
class OptionLink:
    """One answer the phone can tap: the text of the choice and the full URL that confirms it."""

    label: str
    url: str


@dataclass(frozen=True)
class Notice:
    """What the owner's phone is told. `link` is a full URL; `options` are shown as links under
    the text, at most `MAX_OPTIONS`, and only when the whole message still fits."""

    title: str
    body: str
    urgent: bool = False
    link: str | None = None
    options: tuple[OptionLink, ...] = ()


def message_text(notice: Notice) -> str:
    """The message Pushover is given: the body, and with options an escaped body followed by one
    anchor for each option. Pushover renders anchors only in an HTML message."""
    if not notice.options:
        return notice.body
    anchors = [
        f'<a href="{html.escape(item.url)}">{html.escape(item.label, quote=False)}</a>'
        for item in notice.options
    ]
    return "\n".join([html.escape(notice.body, quote=False), *anchors])


def with_options(notice: Notice, options: tuple[OptionLink, ...]) -> Notice:
    """`notice` with `options` when there are few enough and the message fits Pushover's limit,
    else `notice` as it is, whose link opens the page that holds every choice."""
    if not options or len(options) > MAX_OPTIONS:
        return notice
    fitted = replace(notice, options=options)
    if len(message_text(fitted)) > MAX_BODY:
        return notice
    return fitted


class UndeliveredError(Exception):
    """Pushover did not take a message. `permanent` means sending it again fails the same way.

    The text never holds a credential or what Pushover said back.
    """

    def __init__(
        self, message: str, *, retry_after: float | None = None, permanent: bool = False
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.permanent = permanent


def loopback(base_url: str) -> bool:
    try:
        parts = urlsplit(base_url)
        host = parts.hostname
        return (
            parts.scheme in ("http", "https")
            and host is not None
            and (host == "localhost" or ipaddress.ip_address(host).is_loopback)
        )
    except ValueError:
        return False


def messages_url(base_url: str = PUSHOVER) -> str:
    """The messages endpoint on Pushover, or on a loopback address for a test."""
    if base_url != PUSHOVER and not loopback(base_url):
        raise ValueError("the Pushover address is fixed")
    return f"{base_url.rstrip('/')}{ENDPOINT}"


def check_limits(notice: Notice) -> None:
    """Raises `UndeliveredError` (permanent) when Pushover would refuse the notice for its size."""
    if (
        not notice.body
        or len(notice.title) > MAX_TITLE
        or len(message_text(notice)) > MAX_BODY
        or len(notice.options) > MAX_OPTIONS
        or len(notice.link or "") > MAX_URL
    ):
        raise UndeliveredError("the message is outside Pushover's limits", permanent=True)


def form(token: str, user: str, notice: Notice) -> dict[str, str]:
    """The form to post for `notice`. Priority is 1 for urgent and 0 otherwise, never 2."""
    check_limits(notice)
    fields = {
        "token": token,
        "user": user,
        "title": notice.title,
        "message": message_text(notice),
        "priority": "1" if notice.urgent else "0",
    }
    if notice.options:
        fields["html"] = "1"
    if notice.link is not None:
        fields["url"] = notice.link
        fields["url_title"] = LINK_TITLE
    return fields


def judge(status: int, body: bytes, retry_after: str | None = None) -> None:
    """Returns when the reply is an acceptance, else raises `UndeliveredError`."""
    if status == 200:
        if accepted(body):
            return
        raise UndeliveredError("Pushover sent a reply that is not an acceptance")
    if status == 429 or status >= 500:
        raise UndeliveredError(
            f"Pushover could not take the message ({status})",
            retry_after=retry_after_seconds(retry_after),
        )
    if 400 <= status < 500:
        raise UndeliveredError(f"Pushover refused the message ({status})", permanent=True)
    raise UndeliveredError(f"Pushover answered with {status}", permanent=True)


def accepted(body: bytes) -> bool:
    if len(body) > MAX_REPLY:
        return False
    try:
        reply = json.loads(body)
    except ValueError:
        return False
    return isinstance(reply, dict) and type(reply.get("status")) is int and reply["status"] == 1


def retry_after_seconds(header: str | None) -> float | None:
    """The wait in seconds the header asks for, 1 to 3600; anything else is no hint."""
    raw = (header or "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 4:
        seconds = int(raw)
        if MIN_RETRY_AFTER <= seconds <= MAX_RETRY_AFTER:
            return float(seconds)
    return None
