"""The commit file in the state bucket, read and written against the stand-in's S3."""

import json
import threading
from pathlib import Path

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import commits
from relay_cloud.aws import Connection
from relay_cloud.checkout import Checkout
from relay_cloud.errors import CloudError
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto

BUCKET = "state-bucket-for-the-commit-file"
HEAD = "1a225f9564f5" + "0" * 28
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def connection(world: tuple[Moto, Sandbox]) -> Connection:
    moto, _ = world
    moto.client("s3").create_bucket(
        Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
    )
    return Connection("stand-in", REGION, StandIn(moto.endpoint))


def put(connection: Connection, built: dict[str, str]) -> bool:
    return commits.add(connection, BUCKET, ACCOUNT, built, source=Checkout(ROOT), env={})


def stored(moto: Moto) -> list[dict[str, str]]:
    body = moto.client("s3").get_object(Bucket=BUCKET, Key=commits.KEY)["Body"].read()
    return list(json.loads(body)["entries"])


def test_a_missing_file_is_no_records_and_the_first_write_makes_it(
    world: tuple[Moto, Sandbox], connection: Connection
) -> None:
    assert commits.load(connection, BUCKET, ACCOUNT) == {}
    assert put(connection, {"sha-one": HEAD}) is False
    assert commits.load(connection, BUCKET, ACCOUNT) == {"sha-one": HEAD}
    assert [e["sha"] for e in stored(world[0])] == ["sha-one"]


def test_a_damaged_file_is_replaced_under_its_own_etag_and_says_so(
    world: tuple[Moto, Sandbox], connection: Connection
) -> None:
    moto = world[0]
    moto.client("s3").put_object(Bucket=BUCKET, Key=commits.KEY, Body=b"{not json")
    assert put(connection, {"sha-one": HEAD}) is True
    assert [e["sha"] for e in stored(moto)] == ["sha-one"]
    assert put(connection, {"sha-one": HEAD}) is False
    moto.client("s3").put_object(Bucket=BUCKET, Key=commits.KEY, Body=b'{"entries": 5}')
    assert put(connection, {"sha-two": HEAD}) is True
    assert "was damaged" in commits.DAMAGED_LINE


def test_a_conditional_write_that_loses_is_read_again_and_made_once_more(
    world: tuple[Moto, Sandbox], connection: Connection
) -> None:
    moto = world[0]
    put(connection, {"sha-one": HEAD})
    moto.hold("s3:PutCommitsFile")
    done: list[bool] = []
    worker = threading.Thread(target=lambda: done.append(put(connection, {"sha-two": HEAD})))
    worker.start()
    moto.wait_held("s3:PutCommitsFile")
    moto.client("s3").delete_object(Bucket=BUCKET, Key=commits.KEY)
    moto.release("s3:PutCommitsFile")
    worker.join(timeout=60)
    assert done == [False]
    assert [e["sha"] for e in stored(moto)] == ["sha-two"]


def test_a_read_error_stops_the_command_and_a_missing_key_does_not(
    world: tuple[Moto, Sandbox], connection: Connection
) -> None:
    moto = world[0]
    put(connection, {"sha-one": HEAD})
    moto.make_unreadable(commits.KEY)
    try:
        with pytest.raises(CloudError, match=r"I couldn't read settings/commits\.json"):
            commits.load(connection, BUCKET, ACCOUNT)
        with pytest.raises(CloudError, match="I changed nothing"):
            put(connection, {"sha-two": HEAD})
    finally:
        moto.make_unreadable(None)
    assert [e["sha"] for e in stored(moto)] == ["sha-one"]
