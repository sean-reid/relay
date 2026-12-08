"""The marker that says a removal began: settings/removing.json in the state bucket, written before
the first thing is deleted and never written twice."""

import json
from dataclasses import asdict, dataclass, replace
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
    deleting_since: str = ""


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


def require_same_install(
    found: Marker, account: str, region: str, prefix: str, bucket: str
) -> None:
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
        require_same_install(before, account, region, prefix, bucket)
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
    require_same_install(found, account, region, prefix, bucket)
    return False


def require_recorded(found: Marker, inventory: Inventory) -> None:
    """On a run that continues one, everything the state still records was recorded when the
    removal began. Anything else was added since, and is not this removal's to delete."""
    began = {(kind, ident) for kind, ident in found.things}
    added = sorted(r.address for r in inventory.resources if (r.type, r.id) not in began)
    if added:
        raise CloudError(
            f"The platform state records {', '.join(added[:5])}, which was not there when this "
            f"removal began on {found.started_at[:10]}. Something was added to the state since, "
            "so I won't delete it. I changed nothing. Take it out of the state or put it back "
            "where it came from, and run me again."
        )


def finish(s3: Any, bucket: str, account: str) -> None:
    """Deletes the marker, as the last step of a removal that left the platform's state empty, so
    that `up` can set the install up again."""
    try:
        s3.delete_object(Bucket=bucket, Key=REMOVING_KEY, ExpectedBucketOwner=account)
    except (ClientError, BotoCoreError):
        raise CloudError(
            f"The platform is removed, but I couldn't delete {REMOVING_KEY} from {bucket}, and "
            "`up` refuses while it is there. Run me again, or delete it yourself."
        ) from None


def begin_deleting(s3: Any, bucket: str, account: str, found: Marker) -> Marker:
    """Records in the marker that deletion is about to start, before the first object goes. From
    then on the removal can be finished and no longer cancelled."""
    if found.deleting_since:
        return found
    marked = replace(found, deleting_since=datetime.now(UTC).isoformat(timespec="seconds"))
    try:
        s3.put_object(
            Bucket=bucket,
            Key=REMOVING_KEY,
            Body=json.dumps(asdict(marked), indent=2).encode() + b"\n",
            ContentType="application/json",
            ExpectedBucketOwner=account,
        )
    except (ClientError, BotoCoreError):
        raise CloudError(
            f"I couldn't record in {REMOVING_KEY} that deletion is starting, so I deleted "
            "nothing. Check the profile's S3 access and run me again."
        ) from None
    return marked


def way_on(found: Marker | None) -> str:
    """How the owner goes on with a removal that was begun: finish it, and undo it while nothing
    has been deleted."""
    finish = "Run `uv run relay-cloud down` to finish it"
    if found is not None and not found.deleting_since:
        return f"{finish}, or `uv run relay-cloud down --cancel` to undo it."
    return f"{finish}."


def peek(s3: Any, bucket: str, account: str) -> Marker | None:
    """The marker if it can be read, and None when it can't, for a message that only advises."""
    try:
        return read(s3, bucket, account)
    except CloudError:
        return None
