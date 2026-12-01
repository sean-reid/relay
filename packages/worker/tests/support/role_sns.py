"""What the worker's notices do to SNS: the real `SnsChannel` publishing through a checked client."""

from datetime import UTC, datetime

import boto3
from botocore.stub import Stubber
from iam_text import Check

from relay_controller.messages import Kind, compose, loop_key
from relay_controller.sns_channel import SnsChannel

WHEN = datetime(2026, 11, 29, tzinfo=UTC)
TOPIC = "arn:aws:sns:eu-west-2:123456789012:relay-owner"


def published_checks() -> list[Check]:
    """The IAM checks of one notice sent through `SnsChannel`, as botocore built the request."""
    client = boto3.client(
        "sns", region_name="eu-west-2", aws_access_key_id="test", aws_secret_access_key="test"
    )
    topics: list[str] = []
    client.meta.events.register(
        "before-parameter-build.sns.Publish", lambda params, **_: topics.append(params["TopicArn"])
    )
    stubber = Stubber(client)
    stubber.add_response("publish", {"MessageId": "m-1"})
    message = compose(Kind.LOOP_STOPPED, loop_key(WHEN), at=WHEN)
    with stubber:
        SnsChannel(TOPIC, client=client).send(message)
    return [_check(topic) for topic in topics]


def _check(topic: str) -> Check:
    name = "owner" if topic == TOPIC else topic
    return Check("sns:Publish", "sns", name, name, (), "")
