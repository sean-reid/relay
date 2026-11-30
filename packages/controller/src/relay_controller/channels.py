"""Where a message goes: a channel sends it, or says why it could not."""

import ipaddress
from collections.abc import Callable, Mapping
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

type Post = Callable[[str, Mapping[str, str], float], httpx2.Response]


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


def _post(url: str, data: Mapping[str, str], timeout: float) -> httpx2.Response:
    with httpx2.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        return client.post(url, data=data)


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
        form = self._form(message)
        try:
            response = self._post(self._url, form, self._timeout)
        except httpx2.TimeoutException:
            raise ChannelError("Pushover did not answer in time") from None
        except (httpx2.HTTPError, httpx2.InvalidURL):
            raise ChannelError("Pushover could not be reached") from None
        _judge(response)

    def _form(self, message: Message) -> dict[str, str]:
        form = {
            "token": self._token,
            "user": self._user,
            "title": message.title,
            "message": message.body,
            "priority": "1" if message.urgent else "0",
        }
        if message.link is not None and self._dashboard is not None:
            form["url"] = join_link(self._dashboard, message.link)
            form["url_title"] = LINK_TITLE
        if (
            not message.body
            or len(message.title) > MAX_TITLE
            or len(message.body) > MAX_BODY
            or len(form.get("url", "")) > MAX_URL
        ):
            raise ChannelError("the message is outside Pushover's limits", permanent=True)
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
    """The wait in seconds the header asks for; a date or anything else is no hint."""
    raw = response.headers.get("Retry-After", "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 10:
        return float(int(raw))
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
