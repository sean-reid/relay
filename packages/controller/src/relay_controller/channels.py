"""Where a message goes: a channel sends it, or says why it could not."""

import ipaddress
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx2

from relay_controller.messages import Message, join_link

PUSHOVER = "https://api.pushover.net"
ENDPOINT = "/1/messages.json"
TOKEN_VARIABLE = "PUSHOVER_API_TOKEN"
USER_VARIABLE = "PUSHOVER_USER_KEY"
DASHBOARD_VARIABLE = "RELAY_DASHBOARD_URL"
LINK_TITLE = "Open in relay"
TIMEOUT_SECONDS = 5.0
MAX_TITLE = 250
MAX_BODY = 1024
MAX_URL = 512
MAX_REPLY = 65536
MIN_RETRY_AFTER = 1
MAX_RETRY_AFTER = 3600
REFUSED = "ChannelRefused"
FAILED = "ChannelError"

type Post = Callable[[str, Mapping[str, str], float, threading.Event], httpx2.Response]


class ChannelError(Exception):
    """A message was not sent. `permanent` means sending it again will fail the same way.

    `retry_after` is the wait in seconds the service asked for. The text never holds a
    credential or what the service said back.
    """

    def __init__(
        self, message: str, *, retry_after: float | None = None, permanent: bool = False
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.permanent = permanent


class Channel(Protocol):
    def send(self, message: Message) -> None:
        """Send `message` once, or raise `ChannelError`."""
        ...


def error_word(error: ChannelError) -> str:
    """The word a delivery stores for `error`: one for a refusal, another for what may pass."""
    return REFUSED if error.permanent else FAILED


# iter_bytes hands over decoded bytes, so the copy must not say they are still encoded.
_CODED = frozenset({"content-encoding", "content-length", "transfer-encoding"})


class _StoppedError(Exception):
    pass


def _post(
    url: str, data: Mapping[str, str], timeout: float, stop: threading.Event
) -> httpx2.Response:
    """The reply, read in pieces so that a stop or MAX_REPLY ends the read at once."""
    client = httpx2.Client(timeout=timeout, follow_redirects=False, trust_env=False)
    with client, client.stream("POST", url, data=data) as response:
        body = bytearray()
        for chunk in response.iter_bytes():
            if stop.is_set():
                raise _StoppedError
            body += chunk
            if len(body) > MAX_REPLY:
                break
        headers = {
            name: value for name, value in response.headers.items() if name.lower() not in _CODED
        }
        return httpx2.Response(response.status_code, headers=headers, content=bytes(body))


@dataclass
class _Result:
    response: httpx2.Response | None = None
    failure: str | None = None


def _loopback(base_url: str) -> bool:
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


class PushoverChannel:
    """Pushes a message to the owner's phone with one HTTPS POST to Pushover.

    An urgent message goes at priority 1 and any other at 0. Priority 2 is never used: it asks
    for retry and expire parameters and repeats until acknowledged. `base_url` is Pushover's,
    or a loopback address for a test. `dashboard` is the address links point at; without it a
    message goes without one.
    """

    def __init__(
        self,
        token: str,
        user: str,
        *,
        base_url: str = PUSHOVER,
        dashboard: str | None = None,
        post: Post = _post,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        if base_url != PUSHOVER and not _loopback(base_url):
            raise ValueError("the Pushover address is fixed")
        if dashboard is not None:
            join_link(dashboard, "/")
        self._token = token
        self._user = user
        self._url = f"{base_url.rstrip('/')}{ENDPOINT}"
        self._dashboard = dashboard
        self._post = post
        self._timeout = timeout

    def __repr__(self) -> str:
        return "PushoverChannel()"

    def send(self, message: Message) -> None:
        result = self._exchange(message)
        if result.response is not None:
            _judge(result.response)
        elif result.failure == "late":
            raise ChannelError("Pushover did not answer in time")
        else:
            raise ChannelError("Pushover could not be reached")

    def _exchange(self, message: Message) -> _Result:
        """One post, ended at the deadline wherever it is, name lookup included."""
        form = self._form(message)
        result, stop = _Result(), threading.Event()

        def work() -> None:
            try:
                result.response = self._post(self._url, form, self._timeout, stop)
            except httpx2.TimeoutException:
                result.failure = "late"
            except Exception:
                result.failure = "down"

        worker = threading.Thread(target=work, daemon=True)
        deadline = time.monotonic() + self._timeout
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            stop.set()
            return _Result(failure="late")
        return result

    def _form(self, message: Message) -> dict[str, str]:
        link = None
        if message.link is not None and self._dashboard is not None:
            link = join_link(self._dashboard, message.link)
        if (
            not message.body
            or len(message.title) > MAX_TITLE
            or len(message.body) > MAX_BODY
            or len(link or "") > MAX_URL
        ):
            raise ChannelError("the message is outside Pushover's limits", permanent=True)
        form = {
            "token": self._token,
            "user": self._user,
            "title": message.title,
            "message": message.body,
            "priority": "1" if message.urgent else "0",
        }
        if link is not None:
            form["url"] = link
            form["url_title"] = LINK_TITLE
        return form


def _judge(response: httpx2.Response) -> None:
    status = response.status_code
    if status == 200:
        if _accepted(response):
            return
        raise ChannelError("Pushover sent a reply that is not an acceptance")
    if status == 429 or status >= 500:
        raise ChannelError(
            f"Pushover could not take the message ({status})",
            retry_after=_retry_after(response),
        )
    if 400 <= status < 500:
        raise ChannelError(f"Pushover refused the message ({status})", permanent=True)
    raise ChannelError(f"Pushover answered with {status}", permanent=True)


def _accepted(response: httpx2.Response) -> bool:
    if len(response.content) > MAX_REPLY:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and type(body.get("status")) is int and body["status"] == 1


def _retry_after(response: httpx2.Response) -> float | None:
    """The wait in seconds the header asks for, 1 to 3600; anything else is no hint."""
    raw = response.headers.get("Retry-After", "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 4:
        seconds = int(raw)
        if MIN_RETRY_AFTER <= seconds <= MAX_RETRY_AFTER:
            return float(seconds)
    return None


def pushover_from_environment(env: Mapping[str, str]) -> PushoverChannel | None:
    """The Pushover channel `env` configures, or None when the token or the user key is missing.

    `RELAY_DASHBOARD_URL`, when set, is the address links point at; one that is not https, or
    http on this machine, raises `ValueError`.
    """
    token = env.get(TOKEN_VARIABLE, "").strip()
    user = env.get(USER_VARIABLE, "").strip()
    if not token or not user:
        return None
    return PushoverChannel(token, user, dashboard=env.get(DASHBOARD_VARIABLE) or None)
