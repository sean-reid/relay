"""Reads the topic's records and posts each to Pushover, holding the two credentials only in memory."""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_domain import notice, pushover
from relay_domain.phone import Notice, UndeliveredError
from relay_domain.pushover import PUSHOVER
from relay_notify.cap import Admitted, Announce, Cap, CapBusyError, CapError, Dropped
from relay_notify.pushover import TIMEOUT_SECONDS, deliver

log = logging.getLogger("relay_notify")
DROPPED = "a notice was dropped"
NOT_FOUND = "ParameterNotFound"


class NotSetUpError(Exception):
    """Neither of the two Pushover parameters exists."""


class Notifier:
    """Posts each record of an SNS event to Pushover.

    The token and user key are read from the two SSM parameters named at construction, on the first
    record, and kept for the life of this object. A refusal Pushover will always give is logged and
    dropped, and the next record reads the parameters again. Anything that may pass raises after
    every record has been tried, so the topic retries the delivery. A link that does not start
    with `link_prefix` is left off the notice, and the option links are all left off if any one
    does not; with no prefix every link is. An install with no Pushover parameters forwards
    nothing, and that is not an error: the owner's email subscription still gets every message.
    One parameter without the other is a misconfiguration and raises.

    With a `cap`, a message over it is dropped, and the first drop in each window forwards one
    notice saying until when. A count that cannot be used lets the message through.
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
        cap: Cap | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cap = cap
        self._clock = clock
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
            except CapBusyError as error:
                log.warning("the notice count was busy, so a message waits for its retry")
                retry = retry or error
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
        if found.link is not None and not self._allowed(found.link):
            found = replace(found, link=None)
        if not all(self._allowed(item.url) for item in found.options):
            found = replace(found, options=())
        try:
            token, user = self._credentials()
        except NotSetUpError:
            log.warning("Pushover is not set up, so this notice was not forwarded")
            return
        slot = self._take(found)
        if isinstance(slot, Dropped):
            self._drop(slot, token, user)
            return
        try:
            deliver(self._url, pushover.form(token, user, found), self._timeout)
        except Exception:
            if (
                slot is not None
                and self._cap is not None
                and not self._cap.release(found.urgent, slot.at)
            ):
                log.warning("a slot in the notice count could not be given back")
            raise
        log.info("a notice was delivered")

    def _allowed(self, link: str) -> bool:
        return bool(self._prefix) and link.startswith(self._prefix)

    def _take(self, found: Notice) -> Admitted | Dropped | None:
        """The cap's verdict on `found`; None when there is no cap or its count cannot be used."""
        if self._cap is None:
            return None
        try:
            return self._cap.admit(found.urgent, int(self._clock()))
        except CapBusyError:
            raise
        except (CapError, BotoCoreError) as error:
            log.warning("the notice count could not be used (%s)", type(error).__name__)
            return None

    def _drop(self, dropped: Dropped, token: str, user: str) -> None:
        until = datetime.fromtimestamp(dropped.until, UTC)
        kind = "an urgent notice" if dropped.urgent else "a notice"
        log.error("%s: %s is over the cap until %s", DROPPED, kind, _when(until, False))
        if dropped.announce is not None:
            self._announce(dropped.announce, token, user)

    def _announce(self, due: Announce, token: str, user: str) -> None:
        until = _when(datetime.fromtimestamp(due.until, UTC), due.day)
        who = "notices, urgent ones too, are" if due.urgent else "ordinary notices are"
        text = Notice(notice.DEFAULT_TITLE, f"{who} being dropped until {until}", due.urgent)
        try:
            deliver(self._url, pushover.form(token, user, text), self._timeout)
        except UndeliveredError as error:
            log.warning("the notice that notices are being dropped was not delivered: %s", error)
            return
        if self._cap is not None and not self._cap.told(due.marker, int(self._clock())):
            log.warning("the notice that notices are being dropped could not be recorded")

    def _credentials(self) -> tuple[str, str]:
        if self._secrets is None:
            token, user = (self._read(name) for name in self._names)
            if token is None and user is None:
                raise NotSetUpError
            for name, value in zip(self._names, (token, user), strict=True):
                if value is None:
                    raise ClientError(
                        {"Error": {"Code": NOT_FOUND, "Message": name}}, "GetParameter"
                    )
            self._secrets = (str(token), str(user))
        return self._secrets

    def _read(self, name: str) -> str | None:
        try:
            reply = self._ssm.get_parameter(Name=name, WithDecryption=True)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == NOT_FOUND:
                return None
            raise
        return str(reply["Parameter"]["Value"]).strip()


def _when(at: datetime, day: bool) -> str:
    """`at` as the notice and the log give it: the time, and the date when the day's cap is it."""
    return f"{at:%H:%M} UTC on {at.day} {at:%b}" if day else f"{at:%H:%M} UTC"
