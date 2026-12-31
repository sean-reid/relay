"""A seeded scenario kept as the records and evidence its first build wrote, so later tests that ask
for it get the same runs back without carrying them again."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

MAX_AGE = timedelta(minutes=10)
# `live` is aged against the clock in seconds, so it is built at each asking.
UNSNAPSHOTTED = frozenset({"long", "long-large", "live"})


@dataclass
class Snapshot:
    items: list[dict[str, Any]]
    evidence: list[tuple[str, bytes, str]]
    ids: dict[str, Any]
    scripts: dict[str, Any]
    built: datetime


def fresh(snapshot: Snapshot, now: datetime) -> bool:
    """Run ages and the evidence month are stamped at build time, so an old snapshot is rebuilt."""
    same_month = (snapshot.built.year, snapshot.built.month) == (now.year, now.month)
    return same_month and now - snapshot.built <= MAX_AGE


def take(
    dynamodb: Any,
    table: str,
    s3: Any,
    bucket: str,
    ids: dict[str, Any],
    scripts: dict[str, Any],
    built: datetime | None = None,
) -> Snapshot:
    items = [
        item
        for page in dynamodb.get_paginator("scan").paginate(TableName=table, ConsistentRead=True)
        for item in page["Items"]
    ]
    evidence = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for entry in page.get("Contents", []):
            got = s3.get_object(Bucket=bucket, Key=entry["Key"])
            evidence.append((entry["Key"], got["Body"].read(), got.get("ContentType", "")))
    return Snapshot(items, evidence, dict(ids), dict(scripts), built or datetime.now(UTC))


def restore(snapshot: Snapshot, dynamodb: Any, table: str, s3: Any, bucket: str) -> None:
    for start in range(0, len(snapshot.items), 25):
        chunk = snapshot.items[start : start + 25]
        pending = {table: [{"PutRequest": {"Item": item}} for item in chunk]}
        while pending:
            pending = dynamodb.batch_write_item(RequestItems=pending)["UnprocessedItems"]
    for key, body, kind in snapshot.evidence:
        extra = {"ContentType": kind} if kind else {}
        s3.put_object(Bucket=bucket, Key=key, Body=body, **extra)
