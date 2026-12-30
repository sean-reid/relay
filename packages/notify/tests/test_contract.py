"""A notice sent by the real SnsChannel reaches Pushover through the real handler."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from pushover_server import Server
from pushover_server import pushover as pushover

from notify_support import TOKEN, USER, notifier, read_secrets
from relay_controller.messages import Ident, Kind, compose, loop_key, question_key, run_key
from relay_controller.sns_channel import SnsChannel
from relay_domain.answer_link import option_of, verify
from relay_domain.states import RunState

TOPIC = "arn:aws:sns:eu-west-2:123456789012:relay-owner"
RUN = Ident("0194f5a0-0000-7000-8000-000000000001")
WHEN = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
DASHBOARD = "https://relay.example.com"


def published(message: Any, answer_key: str | None = None) -> dict[str, Any]:
    """The request the channel's client builds for `message`, as botocore validated it."""
    client = boto3.client("sns", region_name="eu-west-2")
    seen: list[dict[str, Any]] = []
    client.meta.events.register(
        "before-parameter-build.sns.Publish", lambda params, **_: seen.append(dict(params))
    )
    stubber = Stubber(client)
    stubber.add_response("publish", {"MessageId": "m-1"})
    with stubber:
        SnsChannel(TOPIC, dashboard=DASHBOARD, answer_key=answer_key, client=client).send(message)
    (request,) = seen
    return request


def delivered(request: dict[str, Any]) -> dict[str, Any]:
    """The event Lambda hands a function subscribed to the topic for that request."""
    attributes = {
        name: {"Type": item["DataType"], "Value": item["StringValue"]}
        for name, item in request.get("MessageAttributes", {}).items()
    }
    sns = {
        "Type": "Notification",
        "MessageId": "m-1",
        "TopicArn": request["TopicArn"],
        "Subject": request.get("Subject"),
        "Message": json.loads(request["Message"])["default"],
        "MessageAttributes": attributes,
    }
    return {"Records": [{"EventSource": "aws:sns", "EventVersion": "1.0", "Sns": sns}]}


@pytest.mark.parametrize("urgent", [True, False])
def test_what_the_channel_publishes_is_what_pushover_receives(
    pushover: Server, ssm: tuple[Any, Stubber], urgent: bool
) -> None:
    message = compose(
        Kind.RUN_FAILED,
        run_key(RUN, RunState.FAILED),
        project=Ident("finite-model"),
        run_id=RUN,
        state=RunState.FAILED,
        at=WHEN,
        urgent=urgent,
    )
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(delivered(published(message)))
    (seen,) = pushover.seen
    assert seen.form == {
        "token": TOKEN,
        "user": USER,
        "title": message.title,
        "message": message.body,
        "priority": "1" if urgent else "0",
        "url": f"{DASHBOARD}/runs/{RUN}",
        "url_title": "Open in relay",
    }


def test_a_message_without_a_link_arrives_without_a_url(
    pushover: Server, ssm: tuple[Any, Stubber]
) -> None:
    message = replace(compose(Kind.LOOP_STOPPED, loop_key(WHEN), at=WHEN), link=None)
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(delivered(published(message)))
    (seen,) = pushover.seen
    assert seen.form["title"] == message.title
    assert seen.form["message"] == message.body
    assert "url" not in seen.form


KEY = "answer-link-key-for-tests-0123456789abcdef"


def question(choices: tuple[str, ...]) -> Any:
    message = compose(
        Kind.QUESTION,
        question_key(RUN, Ident("api-1")),
        project=Ident("finite-model"),
        run_id=RUN,
        question_id=Ident("api-1-1"),
        count=1,
        at=WHEN,
        answer_version=0,
    )
    assert message.answerable is not None
    return replace(message, answerable=replace(message.answerable, choices=choices))


def anchors(text: str) -> list[tuple[str, str]]:
    return re.findall(r'<a href="([^"]+)">([^<]+)</a>', text)


def test_a_question_reaches_pushover_with_one_signed_link_for_each_choice(
    pushover: Server, ssm: tuple[Any, Stubber]
) -> None:
    message = question(("Keep it", "Drop <it> & go", "Stop this task"))
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(delivered(published(message, KEY)))
    (seen,) = pushover.seen
    assert seen.form["html"] == "1"
    assert len(seen.form["message"]) <= 1024
    assert seen.form["message"].startswith(message.body)
    links = anchors(seen.form["message"])
    assert [label for _, label in links] == ["Keep it", "Drop &lt;it&gt; &amp; go"]
    for index, (url, _) in enumerate(links):
        assert url.startswith(f"{DASHBOARD}/a/")
        claims = verify(KEY.encode(), url.removeprefix(f"{DASHBOARD}/a/"), WHEN)
        assert claims.option == option_of(index, ("Keep it", "Drop <it> & go")[index])
    assert seen.form["url"].startswith(f"{DASHBOARD}/a/")
    assert (
        verify(KEY.encode(), seen.form["url"].removeprefix(f"{DASHBOARD}/a/"), WHEN).option is None
    )


def test_option_links_off_the_dashboard_are_not_forwarded(
    pushover: Server, ssm: tuple[Any, Stubber]
) -> None:
    message = question(("Keep it", "Drop it"))
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url, "https://elsewhere.example.com/").process(
            delivered(published(message, KEY))
        )
    (seen,) = pushover.seen
    assert "html" not in seen.form
    assert seen.form["message"] == message.body
    assert "url" not in seen.form


def test_a_question_whose_links_do_not_fit_arrives_with_the_page_link_only(
    pushover: Server, ssm: tuple[Any, Stubber]
) -> None:
    message = question(tuple(f"{n} " + "x" * 76 for n in range(4)))
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(delivered(published(message, KEY)))
    (seen,) = pushover.seen
    assert "html" not in seen.form
    assert seen.form["message"] == message.body
    assert seen.form["url"].startswith(f"{DASHBOARD}/a/")
