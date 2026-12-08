"""The marker that says a removal began: settings/removing.json in the state bucket, written before
the first thing is deleted and never written twice."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.settings import REMOVING_KEY

FORMAT = 1


@dataclass(frozen=True)
class Marker:
    started_at: str
    account: str
    region: str
    name_prefix: str
    things: list[list[str]]
    format: int = FORMAT


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "")


def read(s3: Any, bucket: str, account: str) -> Marker | None:
    try:
        body = s3.get_object(Bucket=bucket, Key=REMOVING_KEY, ExpectedBucketOwner=account)[
            "Body"
        ].read()
    except ClientError as error:
        if _code(error) in ("NoSuchKey", "404"):
            return None
        raise CloudError(f"I couldn't read {REMOVING_KEY} from {bucket}.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to read {REMOVING_KEY} from {bucket}.") from None
    try:
        return Marker(**json.loads(body))
    except (ValueError, TypeError):
        raise CloudError(
            f"{REMOVING_KEY} in {bucket} is not something I wrote. I changed nothing. Look at "
            "it before going on."
        ) from None


def _same_install(found: Marker, account: str, region: str, prefix: str, bucket: str) -> None:
    if (found.account, found.region, found.name_prefix) != (account, region, prefix):
        raise CloudError(
            f"{REMOVING_KEY} in {bucket} was written for another install. I changed nothing."
        )


def begin(
    s3: Any, bucket: str, account: str, region: str, prefix: str, inventory: Inventory
) -> bool:
    """Writes the marker unless one is there, and says whether it wrote one. A marker that names
    another account, region or prefix stops the run."""
    before = read(s3, bucket, account)
    if before is not None:
        _same_install(before, account, region, prefix, bucket)
        return False
    made = Marker(
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
        account=account,
        region=region,
        name_prefix=prefix,
        things=[[r.type, r.id] for r in inventory.resources],
    )
    try:
        s3.put_object(
            Bucket=bucket,
            Key=REMOVING_KEY,
            Body=json.dumps(asdict(made), indent=2).encode() + b"\n",
            ContentType="application/json",
            ExpectedBucketOwner=account,
            IfNoneMatch="*",
        )
        return True
    except ClientError as error:
        if _code(error) not in ("PreconditionFailed", "412", "ConditionalRequestConflict"):
            raise CloudError(
                f"I couldn't write {REMOVING_KEY} to {bucket}, so I changed nothing. Check the "
                "profile's S3 access and run me again."
            ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to write {REMOVING_KEY} to {bucket}.") from None
    found = read(s3, bucket, account)
    if found is None:
        raise CloudError(f"{REMOVING_KEY} in {bucket} could not be read back. I changed nothing.")
    _same_install(found, account, region, prefix, bucket)
    return False
