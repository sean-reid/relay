"""The message convention on the owner topic: what a sender publishes and what the phone gets.

A message with `relay.kind` = `notice` is a relay notice: the subject is the title, the body is
the text, `relay.urgent` is `true` or `false`, and `relay.link` is an optional https or http URL.
`relay.options` is optional: a JSON list of at most 4 `{label, url}` entries, each label a choice a
worker wrote, shown on the phone as a link. `relay.page` is there when `relay.link` is signed, and
is the plain address of the same page.
`relay.kind` = `alert` marks text relay wrote that is read like any other message. A message with
neither kind is not relay's: it may name the account, so only some services are given its text.
Any other message (a plain alert, a CloudWatch alarm) is forwarded with its subject as the title
and normal priority.
"""

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from relay_domain.phone import Notice, OptionLink, UndeliveredError
from relay_domain.pushover import MAX_BODY, MAX_OPTIONS, MAX_TITLE, check_limits, with_options

KIND = "relay.kind"
URGENT = "relay.urgent"
LINK = "relay.link"
OPTIONS = "relay.options"
PAGE = "relay.page"
NOTICE = "notice"
ALERT = "alert"
DEFAULT_TITLE = "relay"
MAX_SUBJECT = 100
_SUBJECT = re.compile(r"[\x21-\x7e][\x20-\x7e]{0,99}")


def check_publishable(notice: Notice) -> None:
    """Raises `UndeliveredError` (permanent) unless Pushover and the topic's subject rules take `notice`."""
    check_limits(notice)
    if _SUBJECT.fullmatch(notice.title) is None:
        raise UndeliveredError("the title is not a topic subject", permanent=True)


def attributes(notice: Notice) -> dict[str, dict[str, str]]:
    """The message attributes to publish `notice` with, in the shape SNS's publish takes."""
    found = {
        KIND: {"DataType": "String", "StringValue": NOTICE},
        URGENT: {"DataType": "String", "StringValue": "true" if notice.urgent else "false"},
    }
    if notice.link is not None:
        found[LINK] = {"DataType": "String", "StringValue": notice.link}
    if notice.page is not None:
        found[PAGE] = {"DataType": "String", "StringValue": notice.page}
    if notice.options:
        listed = [{"label": item.label, "url": item.url} for item in notice.options]
        found[OPTIONS] = {"DataType": "String", "StringValue": json.dumps(listed)}
    return found


def alert_attributes() -> dict[str, dict[str, str]]:
    """The attributes that mark a message with no subject as relay's own."""
    return {KIND: {"DataType": "String", "StringValue": ALERT}}


def from_relay(attributes: Mapping[str, Any]) -> bool:
    """Whether relay wrote the record these delivered attributes came with."""
    kind = attributes.get(KIND)
    return isinstance(kind, Mapping) and kind.get("Value") in (NOTICE, ALERT)


def read(subject: str | None, message: str, attributes: Mapping[str, Any]) -> Notice:
    """The notice a topic record holds, from its subject, text, and the attributes Lambda delivers.

    `attributes` maps a name to `{"Type": ..., "Value": ...}`. A notice is returned as published,
    for the sender's limits to judge; anything else is shortened to fit.
    """
    values = {
        name: str(item.get("Value", ""))
        for name, item in attributes.items()
        if isinstance(item, Mapping)
    }
    if values.get(KIND) == NOTICE:
        found = Notice(
            title=subject or DEFAULT_TITLE,
            body=message,
            urgent=values.get(URGENT) == "true",
            link=_link(values.get(LINK)),
            page=_link(values.get(PAGE)),
        )
        return with_options(found, _options(values.get(OPTIONS)))
    return _plain(subject, message)


def _options(value: str | None) -> tuple[OptionLink, ...]:
    """The option links a message attribute lists, or none when it is not a list of them."""
    if not value:
        return ()
    try:
        listed = json.loads(value)
    except ValueError:
        return ()
    if not isinstance(listed, list) or not 0 < len(listed) <= MAX_OPTIONS:
        return ()
    found = []
    for item in listed:
        if not isinstance(item, dict) or set(item) != {"label", "url"}:
            return ()
        label, url = item["label"], _link(item["url"] if isinstance(item["url"], str) else None)
        if not isinstance(label, str) or not label.strip() or url is None:
            return ()
        found.append(OptionLink(label, url))
    return tuple(found)


def _link(value: str | None) -> str | None:
    if not value or any(char.isspace() for char in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return value if parts.scheme in ("http", "https") and parts.hostname else None


def _plain(subject: str | None, message: str) -> Notice:
    title = (subject or DEFAULT_TITLE)[:MAX_TITLE]
    return Notice(title=title, body=(_alarm_text(message) or message or title)[:MAX_BODY])


def _alarm_text(message: str) -> str | None:
    """A CloudWatch alarm's name and reason, or None when `message` is not one."""
    try:
        alarm = json.loads(message)
    except ValueError:
        return None
    if not isinstance(alarm, dict) or not isinstance(alarm.get("AlarmName"), str):
        return None
    reason = alarm.get("NewStateReason")
    return f"{alarm['AlarmName']}: {reason}" if isinstance(reason, str) else alarm["AlarmName"]
