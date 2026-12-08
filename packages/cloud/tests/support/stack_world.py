"""The state bucket of an install the owner's stack looks after, and `down` run in this process
against the stand-in, for the tests that need no OpenTofu."""

import dataclasses
import json
from pathlib import Path
from typing import Any

from sample_record import record as sample

from relay_cloud import bucket, module_record, removal
from relay_cloud.down import DownOptions, down
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto

REGION = "us-west-2"
PREFIX = "relay"


def stack_bucket(moto: Moto) -> tuple[Any, str]:
    """A bucket as `module` leaves it: safe, with its record and its claim."""
    s3 = moto.client("s3")
    name = bucket.name_for(ACCOUNT, REGION, PREFIX)
    s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": REGION})
    s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_encryption(
        Bucket=name,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.put_public_access_block(
        Bucket=name, PublicAccessBlockConfiguration=dict.fromkeys(bucket.PUBLIC_BLOCK, True)
    )
    s3.put_object(Bucket=name, Key="settings/owner.json", Body=b'{"owner": "module"}')
    artifact = {"s3_bucket": name, "s3_key": "artifacts/a.zip", "s3_object_version": "v1"}
    made = dataclasses.replace(
        sample(), state_bucket=name, api_artifact=artifact, broker_artifact=artifact
    )
    module_record.write(s3, made)
    return s3, name


def marker(
    s3: Any, name: str, things: list[list[str]], *, deleting: bool = False, **fields: Any
) -> removal.Held:
    """A marker of a removal, as a first run leaves it."""
    made = removal.Marker(
        "2026-12-01T00:00:00+00:00",
        ACCOUNT,
        REGION,
        PREFIX,
        things,
        token="first",
        step=1,
        **fields,
    )
    held = removal.create(s3, name, ACCOUNT, made)
    assert held is not None
    if deleting:
        held = removal.claim(s3, name, ACCOUNT, held, "first", deleting=True)
    return held


def run_down(moto: Moto, base: Path, **options: Any) -> int:
    given = {"profile": "stand-in", "region": REGION, "confirm_account": ACCOUNT, **options}
    return down(DownOptions(**given), stand_in=StandIn(moto.endpoint), environ={}, base=base)


def outputs_file(base: Path, text: str) -> str:
    path = base / "outputs.json"
    path.write_text(text)
    return str(path)


def table(moto: Moto, name: str = "relay-main") -> None:
    moto.client("dynamodb").create_table(
        TableName=name,
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
    )


def marker_text(s3: Any, name: str) -> str:
    body = s3.get_object(Bucket=name, Key="settings/removing.json")["Body"].read()
    return json.dumps(json.loads(body), sort_keys=True)
