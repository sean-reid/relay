"""Where a message goes: a channel sends it, or says why it could not."""

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol

import httpx2

from relay_controller.messages import Message, join_link
from relay_domain import pushover
from relay_domain.answer_link import LIFETIME, MIN_KEY_BYTES, Claims, link_path, option_of
from relay_domain.phone import MAX_REPLY, Notice, OptionLink, UndeliveredError
from relay_domain.pushover import PUSHOVER as PUSHOVER
from relay_domain.pushover import with_options
from relay_domain.questions import is_stop

TOKEN_VARIABLE = "PUSHOVER_API_TOKEN"
USER_VARIABLE = "PUSHOVER_USER_KEY"
DASHBOARD_VARIABLE = "RELAY_DASHBOARD_URL"
ANSWER_KEY_VARIABLE = "RELAY_ANSWER_LINK_KEY"
TIMEOUT_SECONDS = 5.0
REFUSED = "ChannelRefused"
FAILED = "ChannelError"

type Post = Callable[[str, Mapping[str, str], float, threading.Event], httpx2.Response]


class ChannelError(Exception):
    """A message was not sent. `permanent` means sending it again will fail the same way.

    `retry_after` is the wait in seconds the service asked for and `code` the service's error
    code, when it gave one. The text never holds a credential or what the service said back.
    """

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        permanent: bool = False,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.permanent = permanent
        self.code = code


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


def read_reply(url: str, timeout: float, stop: threading.Event, **request: Any) -> httpx2.Response:
    """The reply to one POST with no proxy and no redirect, read in pieces so that a stop or
    MAX_REPLY ends the read at once."""
    client = httpx2.Client(timeout=timeout, follow_redirects=False, trust_env=False)
    with client, client.stream("POST", url, **request) as response:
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


def _post(
    url: str, data: Mapping[str, str], timeout: float, stop: threading.Event
) -> httpx2.Response:
    return read_reply(url, timeout, stop, data=data)


@dataclass
class _Result:
    response: httpx2.Response | None = None
    failure: str | None = None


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
        answer_key: str | None = None,
        post: Post = _post,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        self._url = pushover.messages_url(base_url)
        if dashboard is not None:
            join_link(dashboard, "/")
        self._answer_key = checked_key(answer_key)
        self._token = token
        self._user = user
        self._dashboard = dashboard
        self._post = post
        self._timeout = timeout

    refusal_cause = "the token and user key"

    def __repr__(self) -> str:
        return "PushoverChannel()"

    def send(self, message: Message) -> None:
        answered = self._exchange(message)
        if isinstance(answered, ChannelError):
            raise answered
        _judge(answered)

    def _exchange(self, message: Message) -> httpx2.Response | ChannelError:
        form = self._form(message)
        return exchange(
            "Pushover", lambda stop: self._post(self._url, form, self._timeout, stop), self._timeout
        )

    def _form(self, message: Message) -> dict[str, str]:
        notice = notice_of(message, self._dashboard, self._answer_key)
        failure = refusal_of(lambda: pushover.check_limits(notice))
        if failure is not None:
            raise failure
        return pushover.form(self._token, self._user, notice)


def exchange(
    service: str, post: Callable[[threading.Event], httpx2.Response], timeout: float
) -> httpx2.Response | ChannelError:
    """The reply to one post, ended at the deadline wherever it is, name lookup included.

    A failure is returned, so a caller raises it from a frame that holds no credential."""
    result, stop = _Result(), threading.Event()

    def work() -> None:
        try:
            result.response = post(stop)
        except httpx2.TimeoutException:
            result.failure = "late"
        except Exception:
            result.failure = "down"

    worker = threading.Thread(target=work, daemon=True)
    deadline = time.monotonic() + timeout
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        stop.set()
        return ChannelError(f"{service} did not answer in time")
    if result.response is not None:
        return result.response
    if result.failure == "late":
        return ChannelError(f"{service} did not answer in time")
    return ChannelError(f"{service} could not be reached")


def checked_key(key: str | None) -> bytes | None:
    """The signing key as bytes, None for no key. A key too short to sign with raises `ValueError`."""
    if not key:
        return None
    if len(key.encode()) < MIN_KEY_BYTES:
        raise ValueError(f"{ANSWER_KEY_VARIABLE} is at least {MIN_KEY_BYTES} bytes")
    return key.encode()


def notice_of(message: Message, dashboard: str | None, answer_key: bytes | None = None) -> Notice:
    """`message` as the phone gets it; its link, a path, is opened on `dashboard` when there is one.

    A message that may answer its question, given a key, links to the page that answers it for
    `LIFETIME` after the message was made. A question that names its choices also gets one link
    for each choice but `STOP`, when they fit the message; otherwise the page link stands alone.
    """
    link = page = None
    options: tuple[OptionLink, ...] = ()
    if message.link is not None and dashboard is not None:
        path = message.link
        answerable = message.answerable
        if answerable is not None and answer_key is not None:
            claims = Claims(
                answerable.run_id,
                answerable.question_id,
                answerable.version,
                message.at + LIFETIME,
            )
            path = link_path(answer_key, claims)
            page = join_link(dashboard, message.link)
            options = tuple(
                OptionLink(
                    choice,
                    join_link(
                        dashboard,
                        link_path(answer_key, replace(claims, option=option_of(index, choice))),
                    ),
                )
                for index, choice in enumerate(answerable.choices)
                if not is_stop(choice)
            )
        link = join_link(dashboard, path)
    notice = Notice(message.title, message.body, message.urgent, link, page=page)
    return with_options(notice, options)


def refusal_of(check: Callable[[], object]) -> ChannelError | None:
    """The `ChannelError` for what `check` raises as `UndeliveredError`, or None. Raised by the caller,
    so the error carries no cause."""
    try:
        check()
    except UndeliveredError as error:
        return ChannelError(str(error), retry_after=error.retry_after, permanent=error.permanent)
    return None


def _judge(response: httpx2.Response) -> None:
    failure = refusal_of(
        lambda: pushover.judge(
            response.status_code,
            response.content[: MAX_REPLY + 1],
            response.headers.get("Retry-After"),
        )
    )
    if failure is not None:
        raise failure


def pushover_from_environment(env: Mapping[str, str]) -> PushoverChannel | None:
    """The Pushover channel `env` configures, or None when the token or the user key is missing.

    `RELAY_DASHBOARD_URL`, when set, is the address links point at; one that is not https, or
    http on this machine, raises `ValueError`. `RELAY_ANSWER_LINK_KEY`, when set, signs the links
    of questions that may be answered from the notice.
    """
    token = env.get(TOKEN_VARIABLE, "").strip()
    user = env.get(USER_VARIABLE, "").strip()
    if not token or not user:
        return None
    return PushoverChannel(
        token,
        user,
        dashboard=env.get(DASHBOARD_VARIABLE) or None,
        answer_key=env.get(ANSWER_KEY_VARIABLE, "").strip() or None,
    )
