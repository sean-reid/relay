"""The owner's phone through an ntfy topic: one JSON publish to the server's root."""

import threading
from collections.abc import Mapping

import httpx2

from relay_controller.channels import (
    ANSWER_KEY_VARIABLE,
    DASHBOARD_VARIABLE,
    TIMEOUT_SECONDS,
    ChannelError,
    checked_key,
    exchange,
    notice_of,
    read_reply,
    refusal_of,
)
from relay_controller.messages import Message, join_link
from relay_domain import ntfy
from relay_domain.phone import MAX_REPLY, Notice


def _post(
    url: str,
    content: bytes,
    headers: Mapping[str, str],
    timeout: float,
    stop: threading.Event,
) -> httpx2.Response:
    return read_reply(url, timeout, stop, content=content, headers=headers)


class NtfyChannel:
    """Publishes a message to an ntfy topic, once per `send`.

    The notice carries its title, body and one link, never the option links. `dashboard` and
    `answer_key` are `PushoverChannel`'s.
    """

    refusal_cause = "the ntfy topic, token and server address"

    def __init__(
        self,
        topic: str,
        *,
        url: str = ntfy.NTFY,
        token: str | None = None,
        dashboard: str | None = None,
        answer_key: str | None = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        self._topic = ntfy.checked_topic(topic)
        self._url = ntfy.checked_url(url)
        self._headers = {"Content-Type": "application/json"}
        if token:
            self._headers["Authorization"] = f"Bearer {ntfy.checked_token(token)}"
        if dashboard is not None:
            join_link(dashboard, "/")
        self._dashboard = dashboard
        self._answer_key = checked_key(answer_key)
        self._timeout = timeout

    def __repr__(self) -> str:
        return "NtfyChannel()"

    def send(self, message: Message) -> None:
        self.publish(notice_of(message, self._dashboard, self._answer_key))

    def publish(self, notice: Notice) -> None:
        """Send `notice` once, or raise `ChannelError`."""
        failure = refusal_of(lambda: ntfy.check_limits(notice))
        if failure is not None:
            raise failure
        response = self._exchange(notice)
        if isinstance(response, ChannelError):
            raise response
        failure = refusal_of(
            lambda: ntfy.judge(
                response.status_code,
                response.content[: MAX_REPLY + 1],
                response.headers.get("Retry-After"),
            )
        )
        if failure is not None:
            raise failure

    def _exchange(self, notice: Notice) -> httpx2.Response | ChannelError:
        content = ntfy.publication(self._topic, notice)
        return exchange(
            "ntfy",
            lambda stop: _post(self._url, content, self._headers, self._timeout, stop),
            self._timeout,
        )


def ntfy_from_environment(env: Mapping[str, str]) -> NtfyChannel | None:
    """The ntfy channel `env` configures, or None when `RELAY_NTFY_TOPIC` is not set.

    A short topic, a server address that is not https or this machine's, or a token with spaces
    raises `ValueError`.
    """
    topic = env.get(ntfy.TOPIC_VARIABLE, "").strip()
    if not topic:
        return None
    return NtfyChannel(
        topic,
        url=env.get(ntfy.URL_VARIABLE, "").strip() or ntfy.NTFY,
        token=env.get(ntfy.TOKEN_VARIABLE, "").strip() or None,
        dashboard=env.get(DASHBOARD_VARIABLE) or None,
        answer_key=env.get(ANSWER_KEY_VARIABLE, "").strip() or None,
    )
