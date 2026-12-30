"""Reads the topic's records and posts each to Pushover and ntfy, holding the credentials only in
memory."""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_domain import notice, ntfy, pushover
from relay_domain.phone import Notice, UndeliveredError
from relay_domain.pushover import PUSHOVER
from relay_notify.cap import Admitted, Announce, Cap, CapBusyError, CapError, Dropped
from relay_notify.delivery import TIMEOUT_SECONDS, deliver, publish

log = logging.getLogger("relay_notify")
DROPPED = "a notice was dropped"
NOT_FOUND = "ParameterNotFound"
SIGNED_PATH = "a/"
OTHERS = Notice(
    "relay: AWS alert",
    "An AWS alarm or budget alert fired for your relay install. The details are in your email.",
)


class NotSetUpError(Exception):
    """Neither of the two Pushover parameters exists."""


@dataclass(frozen=True)
class NtfyParameters:
    """The names of the SSM parameters that hold ntfy's settings."""

    topic: str
    url: str
    token: str


@dataclass(frozen=True)
class _Sink:
    """`own_only` is for a service that is given the text of relay's messages and no other's."""

    name: str
    send: Callable[[Notice], None]
    own_only: bool = False


class Notifier:
    """Posts each record of an SNS event to every phone service that is set up.

    Pushover's token and user key are read from the two SSM parameters named at construction, on
    the first record, and kept for the life of this object. ntfy's topic, server and token are
    read for every record, so a changed or removed topic takes effect at once. A link that does
    not start with `link_prefix` is left off the notice, and the option links are all left off if
    any one does not; with no prefix every link is. ntfy gets no options and no signed link, and
    for a message relay did not write it gets `OTHERS`, with nothing from the message. An
    install with no parameters of either service forwards nothing, and that is not an error: the
    owner's email subscription still gets every message.

    A record is done when one service accepts it; what the others did is logged. When none
    accepts it and one of the failures may pass, it raises after every record has been tried, so
    the topic retries the delivery. A refusal that will always be given is logged and dropped.
    A service whose parameters can't be read, or one Pushover parameter without the other, counts
    as a failure that may pass.

    With a `cap`, a message over it is dropped, and the first drop in each window forwards one
    notice saying until when. A count that cannot be used lets the message through.
    """

    def __init__(
        self,
        ssm: Any,
        token_parameter: str,
        user_parameter: str,
        *,
        ntfy_parameters: NtfyParameters | None = None,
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
        self._ntfy_names = ntfy_parameters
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
                log.error("%s: %s", DROPPED, error)
            except CapBusyError as error:
                log.warning("the notice count was busy, so a message waits for its retry")
                retry = retry or error
            except (ClientError, BotoCoreError) as error:
                log.warning("the notice parameters could not be read (%s)", type(error).__name__)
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
        sinks, broken = self._sinks()
        if not sinks:
            if not broken:
                log.warning("no phone service is set up, so this notice was not forwarded")
                return
            _raise(broken)
        slot = self._take(found)
        if isinstance(slot, Dropped):
            self._drop(slot, sinks)
            return
        own = notice.from_relay(topic.get("MessageAttributes") or {})
        accepted, failed = self._send(sinks, found, own)
        failed = broken + failed
        if not accepted:
            if (
                slot is not None
                and self._cap is not None
                and not self._cap.release(found.urgent, slot.at)
            ):
                log.warning("a slot in the notice count could not be given back")
            _raise(failed)
        log.info("a notice was delivered")
        for error in failed:
            _say_refused(error)

    def _sinks(self) -> tuple[list[_Sink], list[Exception]]:
        """The services that are set up, and why any other could not be looked at."""
        sinks: list[_Sink] = []
        broken: list[Exception] = []
        for find in (self._pushover, self._ntfy):
            try:
                sink = find()
            except (ClientError, BotoCoreError, UndeliveredError) as error:
                broken.append(error)
                continue
            if sink is not None:
                sinks.append(sink)
        return sinks, broken

    def _pushover(self) -> _Sink | None:
        try:
            token, user = self._credentials()
        except NotSetUpError:
            return None

        def send(found: Notice) -> None:
            try:
                deliver(self._url, pushover.form(token, user, found), self._timeout)
            except UndeliveredError as error:
                if error.permanent:
                    self._secrets = None
                raise

        return _Sink("Pushover", send)

    def _ntfy(self) -> _Sink | None:
        if self._ntfy_names is None:
            return None
        topic = self._read(self._ntfy_names.topic)
        if not topic:
            return None
        stored_url = self._read(self._ntfy_names.url)
        url = stored_url or ntfy.NTFY
        token = self._read(self._ntfy_names.token)
        # A move writes the new server before its token, so an unchanged server means the token
        # is this server's.
        if token and self._read(self._ntfy_names.url) != stored_url:
            raise UndeliveredError("the ntfy settings changed while they were read")
        try:
            ntfy.checked_topic(topic)
            url = ntfy.checked_url(url)
            if token:
                ntfy.checked_token(token)
        except ValueError:
            raise UndeliveredError("the ntfy settings are not valid", permanent=True) from None

        def send(found: Notice) -> None:
            plain = replace(found, link=self._plain_link(found), page=None, options=())
            publish(url, topic, token, plain, self._timeout)

        return _Sink("ntfy", send, own_only=True)

    def _plain_link(self, found: Notice) -> str | None:
        """The link to the page that asks for a login, never one that answers by itself."""
        link = found.page or found.link
        if link is None or not self._allowed(link):
            return None
        return None if link.startswith(self._prefix + SIGNED_PATH) else link

    def _send(self, sinks: list[_Sink], found: Notice, own: bool) -> tuple[bool, list[Exception]]:
        accepted = False
        failed: list[Exception] = []
        for sink in sinks:
            try:
                sink.send(OTHERS if sink.own_only and not own else found)
            except UndeliveredError as error:
                failed.append(error)
            except Exception as error:
                # One service's fault must not make the topic send again to another.
                failed.append(UndeliveredError(f"{sink.name} failed ({type(error).__name__})"))
            else:
                accepted = True
        return accepted, failed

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

    def _drop(self, dropped: Dropped, sinks: list[_Sink]) -> None:
        until = datetime.fromtimestamp(dropped.until, UTC)
        kind = "an urgent notice" if dropped.urgent else "a notice"
        log.error("%s: %s is over the cap until %s", DROPPED, kind, _when(until, False))
        if dropped.announce is not None:
            self._announce(dropped.announce, sinks)

    def _announce(self, due: Announce, sinks: list[_Sink]) -> None:
        until = _when(datetime.fromtimestamp(due.until, UTC), due.day)
        who = "notices, urgent ones too, are" if due.urgent else "ordinary notices are"
        text = Notice(notice.DEFAULT_TITLE, f"{who} being dropped until {until}", due.urgent)
        accepted, failed = self._send(sinks, text, own=True)
        for error in failed:
            log.warning("the notice that notices are being dropped was not delivered: %s", error)
        if not accepted:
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


def _raise(failed: list[Exception]) -> None:
    """Raises for a record no service took: what may pass wins, so that it is tried again."""
    for unread in failed:
        if isinstance(unread, UndeliveredError):
            continue
        for error in failed:
            if isinstance(error, UndeliveredError):
                prefix = DROPPED if error.permanent else "a notice was not delivered"
                log.log(
                    logging.ERROR if error.permanent else logging.WARNING, "%s: %s", prefix, error
                )
        raise unread
    text = "; ".join(str(error) for error in failed)
    errors = [error for error in failed if isinstance(error, UndeliveredError)]
    raise UndeliveredError(text, permanent=all(error.permanent for error in errors))


def _say_refused(error: Exception) -> None:
    """Logs what a service did with a notice another one took, which is not sent again."""
    if isinstance(error, UndeliveredError):
        level = logging.ERROR if error.permanent else logging.WARNING
        log.log(level, "one service did not take a notice another took: %s", error)
    else:
        log.warning(
            "one service's parameters could not be read, and another took the notice (%s)",
            type(error).__name__,
        )


def _when(at: datetime, day: bool) -> str:
    """`at` as the notice and the log give it: the time, and the date when the day's cap is it."""
    return f"{at:%H:%M} UTC on {at.day} {at:%b}" if day else f"{at:%H:%M} UTC"
