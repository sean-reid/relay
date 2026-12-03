"""Reads the topic's records and posts each to Pushover, holding the two credentials only in memory."""

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_domain import notice, pushover
from relay_domain.pushover import PUSHOVER, UndeliveredError
from relay_notify.pushover import TIMEOUT_SECONDS, deliver

log = logging.getLogger("relay_notify")
DROPPED = "a notice was dropped"


class Notifier:
    """Posts each record of an SNS event to Pushover.

    The token and user key are read from the two SSM parameters named at construction, on the first
    record, and kept for the life of this object. A refusal Pushover will always give is logged and
    dropped, and the next record reads the parameters again. Anything that may pass raises after
    every record has been tried, so the topic retries the delivery. A link that does not start
    with `link_prefix` is left off the notice; with no prefix every link is.
    """

    def __init__(
        self,
        ssm: Any,
        token_parameter: str,
        user_parameter: str,
        *,
        base_url: str = PUSHOVER,
        link_prefix: str = "",
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        self._prefix = link_prefix
        self._ssm = ssm
        self._names = (token_parameter, user_parameter)
        self._url = pushover.messages_url(base_url)
        self._timeout = timeout
        self._secrets: tuple[str, str] | None = None

    def __repr__(self) -> str:
        return "Notifier()"

    def process(self, event: Mapping[str, Any]) -> None:
        retry: Exception | None = None
        for record in event.get("Records", []):
            try:
                self._record(record)
            except UndeliveredError as error:
                if not error.permanent:
                    log.warning("a notice was not delivered: %s", error)
                    retry = retry or error
                    continue
                self._secrets = None
                log.error("%s: %s", DROPPED, error)
            except (ClientError, BotoCoreError) as error:
                log.warning("the Pushover parameters could not be read (%s)", type(error).__name__)
                retry = retry or error
        if retry is not None:
            raise retry

    def _record(self, record: Any) -> None:
        topic = record.get("Sns") if isinstance(record, Mapping) else None
        if not isinstance(topic, Mapping) or not isinstance(topic.get("Message"), str):
            raise UndeliveredError("the record is not a topic message", permanent=True)
        found = notice.read(
            topic.get("Subject"), topic["Message"], topic.get("MessageAttributes") or {}
        )
        if found.link is not None and not (self._prefix and found.link.startswith(self._prefix)):
            found = replace(found, link=None)
        token, user = self._credentials()
        deliver(self._url, pushover.form(token, user, found), self._timeout)
        log.info("a notice was delivered")

    def _credentials(self) -> tuple[str, str]:
        if self._secrets is None:
            token, user = (self._read(name) for name in self._names)
            self._secrets = (token, user)
        return self._secrets

    def _read(self, name: str) -> str:
        reply = self._ssm.get_parameter(Name=name, WithDecryption=True)
        return str(reply["Parameter"]["Value"]).strip()
