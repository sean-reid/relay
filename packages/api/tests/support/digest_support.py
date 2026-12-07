"""Two servers over one store, one reading every evidence object and one through the digests."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from idp_fixture import FakeIdp

from api_server import call, make_app, serve
from relay_store.backend import Backend
from relay_store.evidence_digest import PARTITION
from relay_store.evidence_s3 import S3Evidence


def s3_of(cloud: Backend) -> S3Evidence:
    assert isinstance(cloud.evidence, S3Evidence)
    return cloud.evidence


def bucket_keys(cloud: Backend) -> list[str]:
    evidence = s3_of(cloud)
    pages = evidence.client.get_paginator("list_objects_v2")
    found = pages.paginate(Bucket=evidence.bucket, Prefix="runs/")
    return [item["Key"] for page in found for item in page.get("Contents", [])]


@contextmanager
def both(cloud: Backend, idp: FakeIdp) -> Iterator[Callable[..., tuple[str, str]]]:
    """A function that asks both servers for a path and returns the two bodies; their statuses
    must agree."""
    with (
        serve(make_app(cloud, idp, digests=False)) as plain,
        serve(make_app(cloud, idp)) as digested,
    ):

        def ask(path: str, **headers: str) -> tuple[str, str]:
            answers = [call(url, idp, "GET", path, headers=headers) for url in (plain, digested)]
            assert answers[0].status_code == answers[1].status_code, [a.text for a in answers]
            return answers[0].text, answers[1].text

        yield ask


def stored(cloud: Backend) -> dict[str, dict[str, Any]]:
    """The digest items in the table by sort key."""
    client = cloud.records.client  # type: ignore[attr-defined]
    items = client.query(
        TableName=cloud.records.table_name,  # type: ignore[attr-defined]
        ConsistentRead=True,
        KeyConditionExpression="pk = :p",
        ExpressionAttributeValues={":p": {"S": PARTITION}},
    )["Items"]
    return {item["sk"]["S"]: item for item in items}
