"""A notice from the real publisher reaches a local ntfy server through the function's real
entry point. SNS, SQS and SSM are moto's, and the queue holds what the topic delivered."""

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws
from pushover_server import Reply, Server, serving

from notify_support import TOKEN_PARAMETER, USER_PARAMETER
from relay_controller.messages import Ident, Kind, Message, compose, question_key, run_key
from relay_controller.sns_channel import SnsChannel
from relay_domain.states import RunState
from relay_lifecycle.aws import Aws
from relay_notify import handler

RUN = Ident("0194f5a0-0000-7000-8000-000000000001")
WHEN = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
DASHBOARD = "https://relay.example.com"
TOPIC = "octo-example-topic-0123"
KEY = "answer-link-key-for-tests-0123456789abcdef"
CHOICES = ("LEAK-keep-it", "LEAK-drop-it")
REGION = "eu-west-2"


@pytest.fixture
def ntfy(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    with mock_aws(), serving() as server:
        server.reply = Reply(body='{"id":"abc123"}')
        ssm = boto3.client("ssm", region_name=REGION)
        parameters = {
            "/relay/secrets/ntfy-topic": TOPIC,
            "/relay/secrets/ntfy-url": server.base_url,
        }
        for name, value in parameters.items():
            ssm.put_parameter(Name=name, Value=value, Type="SecureString")
        for variable, value in zip(
            handler.NTFY_PARAMETERS,
            (*parameters, "/relay/secrets/ntfy-token"),
            strict=True,
        ):
            monkeypatch.setenv(variable, value)
        monkeypatch.setenv(handler.TOKEN_PARAMETER, TOKEN_PARAMETER)
        monkeypatch.setenv(handler.USER_PARAMETER, USER_PARAMETER)
        monkeypatch.setenv(handler.LINK_PREFIX, f"{DASHBOARD}/")
        monkeypatch.delenv(handler.TABLE, raising=False)
        handler.notifier.cache_clear()
        yield server
        handler.notifier.cache_clear()


def delivered_by_the_topic(send: Callable[[Any, str], None]) -> dict[str, Any]:
    """The event made of what the topic delivered, after `send`, to a subscriber that reads the
    default text, as a function does."""
    sns = boto3.client("sns", region_name=REGION)
    sqs = boto3.client("sqs", region_name=REGION)
    topic = sns.create_topic(Name="relay-owner")["TopicArn"]
    queue = sqs.create_queue(QueueName="seen")["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=arn["Attributes"]["QueueArn"])
    send(sns, topic)
    (received,) = sqs.receive_message(QueueUrl=queue)["Messages"]
    delivered = json.loads(received["Body"])
    return {"Records": [{"EventSource": "aws:sns", "Sns": delivered}]}


def through_the_topic(message: Message) -> dict[str, Any]:
    """Publishes `message` as the worker does."""
    return delivered_by_the_topic(
        lambda sns, topic: SnsChannel(topic, dashboard=DASHBOARD, answer_key=KEY, client=sns).send(
            message
        )
    )


def test_the_lifecycle_function_s_alert_arrives_whole(ntfy: Server) -> None:
    text = "relay worker cannot be started: the instance is terminated."
    handler.handle(
        delivered_by_the_topic(lambda sns, topic: Aws(None, None, sns).notify(topic, text))
    )
    (seen,) = ntfy.seen
    assert json.loads(seen.raw)["message"] == text


def test_the_worker_host_s_notice_arrives_whole(ntfy: Server) -> None:
    library = Path(__file__).resolve().parents[3] / "infra" / "worker" / "relay-host-lib.sh"
    (attributes,) = re.findall(r"--message-attributes '([^']+)'", library.read_text())
    handler.handle(
        delivered_by_the_topic(
            lambda sns, topic: sns.publish(
                TopicArn=topic,
                Subject="relay disk is filling",
                Message="The data volume is over 90 percent full.",
                MessageAttributes=json.loads(attributes),
            )
        )
    )
    (seen,) = ntfy.seen
    assert json.loads(seen.raw)["title"] == "relay disk is filling"
    assert json.loads(seen.raw)["message"] == "The data volume is over 90 percent full."


def test_a_failed_run_arrives_with_its_title_text_priority_and_run_link(ntfy: Server) -> None:
    message = compose(
        Kind.RUN_FAILED,
        run_key(RUN, RunState.FAILED),
        project=Ident("finite-model"),
        run_id=RUN,
        state=RunState.FAILED,
        at=WHEN,
        urgent=True,
    )
    handler.handle(through_the_topic(message))
    (seen,) = ntfy.seen
    assert json.loads(seen.raw) == {
        "topic": TOPIC,
        "title": message.title,
        "message": message.body,
        "priority": 4,
        "click": f"{DASHBOARD}/runs/{RUN}",
    }


def test_a_question_that_can_be_answered_from_pushover_reaches_ntfy_unsigned(ntfy: Server) -> None:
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
    message = replace(message, answerable=replace(message.answerable, choices=CHOICES))
    event = through_the_topic(message)
    assert (
        f"{DASHBOARD}/a/" in event["Records"][0]["Sns"]["MessageAttributes"]["relay.link"]["Value"]
    )
    handler.handle(event)
    (seen,) = ntfy.seen
    assert "LEAK" not in seen.raw
    assert "/a/" not in seen.raw
    assert json.loads(seen.raw)["click"] == f"{DASHBOARD}{message.link}"
