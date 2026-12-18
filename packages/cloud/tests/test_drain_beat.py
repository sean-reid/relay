"""The release a loop's beat names is the one the update's wait reads, through the real writer
and the real table."""

from datetime import UTC, datetime

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import drain_wait
from relay_cloud.aws import Connection
from relay_cloud.standin import StandIn
from relay_controller.heartbeat import Heartbeat
from relay_controller.lifebeat import LifeBeats
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle
from stand_in_world import Moto

RELEASE = "0123abc456"


def test_a_beat_written_by_the_loop_is_read_back_with_its_release(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    ddb = moto.client("dynamodb")
    ddb.create_table(
        TableName="relay-main",
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    made = moto.client("ec2").run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1)
    instance = made["Instances"][0]["InstanceId"]
    monkeypatch.setenv("RELAY_HOST_ID", instance)
    connection = Connection("stand-in", REGION, StandIn(moto.endpoint))
    now = datetime.now(UTC)
    lifecycle = DynamoLifecycle(DynamoRecords("relay-main", ddb))
    said: list[str] = []
    beats = LifeBeats(lifecycle, lambda: now, said.append, RELEASE)
    beats(
        Heartbeat(
            at=now, pid=1, host=instance, cycle=1, last="working", limit_seconds=60, started_at=now
        )
    )
    assert said == []
    assert drain_wait.on_release(connection, "relay-main", instance, RELEASE)
    assert not drain_wait.on_release(connection, "relay-main", instance, "fedcba9")
