"""The marker that says a removal began: settings/removing.json in the state bucket.

It is written before the first thing is changed, and every later change to it is conditional on
the ETag that was read, the delete included, so two runs of `down`, or a `down` and a `--cancel`,
cannot both go on. Before each group of changes `down` writes the group's name and the time into
the marker. That write fails if anything else wrote the marker since, and while the record is
recent a cancel refuses, so a cancel cannot complete between `down` checking the marker and
making its change. A stop that is not a crash clears the record, so an interrupted `down` stays
cancellable at once; after a crash it can be cancelled when the record has run out.
"""

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.settings import REMOVING_KEY

FORMAT = 1
LEASE = timedelta(minutes=45)
LOST = ("PreconditionFailed", "412", "ConditionalRequestConflict", "NoSuchKey", "404")


@dataclass(frozen=True)
class Marker:
    started_at: str
    account: str
    region: str
    name_prefix: str
    things: list[list[str]]
    format: int = FORMAT
    deleting_since: str = ""
    cancelling_since: str = ""
    group: str = ""
    group_at: str = ""
    before: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Held:
    """The marker as it was read, and the ETag every change to it must name."""

    marker: Marker
    etag: str


class MarkerChanged(CloudError):  # noqa: N818
    """The marker is not the one this run read: another run or a cancel wrote or deleted it."""


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _body(marker: Marker) -> bytes:
    return json.dumps(asdict(marker), indent=2).encode() + b"\n"


def read_held(s3: Any, bucket: str, account: str) -> Held | None:
    try:
        found = s3.get_object(Bucket=bucket, Key=REMOVING_KEY, ExpectedBucketOwner=account)
    except ClientError as error:
        if _code(error) in ("NoSuchKey", "404"):
            return None
        raise CloudError(f"I couldn't read {REMOVING_KEY} from {bucket}.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to read {REMOVING_KEY} from {bucket}.") from None
    try:
        return Held(Marker(**json.loads(found["Body"].read())), str(found["ETag"]))
    except (ValueError, TypeError):
        raise CloudError(
            f"{REMOVING_KEY} in {bucket} is not something I wrote. I changed nothing. Look at "
            "it before going on."
        ) from None


def read(s3: Any, bucket: str, account: str) -> Marker | None:
    held = read_held(s3, bucket, account)
    return held.marker if held else None


def peek(s3: Any, bucket: str, account: str) -> Marker | None:
    """The marker if it can be read, and None when it can't, for a message that only advises."""
    try:
        return read(s3, bucket, account)
    except CloudError:
        return None


def require_same_install(
    found: Marker, account: str, region: str, prefix: str, bucket: str
) -> None:
    if (found.account, found.region, found.name_prefix) != (account, region, prefix):
        raise CloudError(
            f"{REMOVING_KEY} in {bucket} was written for another install. I changed nothing."
        )


def write(s3: Any, bucket: str, account: str, held: Held, marker: Marker) -> Held:
    """Replaces the marker, only if it is still the one `held` was read from."""
    try:
        done = s3.put_object(
            Bucket=bucket,
            Key=REMOVING_KEY,
            Body=_body(marker),
            ContentType="application/json",
            ExpectedBucketOwner=account,
            IfMatch=held.etag,
        )
    except ClientError as error:
        if _code(error) in LOST:
            raise MarkerChanged(f"{REMOVING_KEY} in {bucket} changed.") from None
        raise CloudError(
            f"I couldn't write {REMOVING_KEY} to {bucket} ({_code(error)}). Check the profile's "
            "S3 access and run me again."
        ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to write {REMOVING_KEY} to {bucket}.") from None
    return Held(marker, str(done["ETag"]))


def remove(s3: Any, bucket: str, account: str, held: Held) -> None:
    """Deletes the marker, only if it is still the one `held` was read from."""
    try:
        s3.delete_object(
            Bucket=bucket, Key=REMOVING_KEY, ExpectedBucketOwner=account, IfMatch=held.etag
        )
    except ClientError as error:
        if _code(error) in LOST:
            raise MarkerChanged(f"{REMOVING_KEY} in {bucket} changed.") from None
        raise CloudError(
            f"I couldn't delete {REMOVING_KEY} from {bucket} ({_code(error)}), and `up` refuses "
            "while it is there. Run me again, or delete it yourself."
        ) from None
    except BotoCoreError:
        raise CloudError(
            f"I couldn't reach S3 to delete {REMOVING_KEY} from {bucket}. Run me again."
        ) from None


def take(
    s3: Any,
    bucket: str,
    account: str,
    region: str,
    prefix: str,
    inventory: Inventory,
    before: dict[str, Any],
) -> tuple[Held, bool]:
    """The marker this run goes on with, and whether it wrote it. It is written, with what the
    install was before the first change, unless one is there; one that is there must be for this
    install, not be half cancelled, and not, before deleting began, have another run working under it. After that a cancel is
    refused anyway, a run that crashed must be able to go on, and OpenTofu's lock keeps two
    destroys apart."""
    held = read_held(s3, bucket, account)
    wrote = False
    if held is None:
        made = Marker(
            started_at=_now(),
            account=account,
            region=region,
            name_prefix=prefix,
            things=[[r.type, r.id] for r in inventory.resources],
            before=before,
        )
        try:
            done = s3.put_object(
                Bucket=bucket,
                Key=REMOVING_KEY,
                Body=_body(made),
                ContentType="application/json",
                ExpectedBucketOwner=account,
                IfNoneMatch="*",
            )
            return Held(made, str(done["ETag"])), True
        except ClientError as error:
            if _code(error) not in ("PreconditionFailed", "412", "ConditionalRequestConflict"):
                raise CloudError(
                    f"I couldn't write {REMOVING_KEY} to {bucket}, so I changed nothing. Check "
                    "the profile's S3 access and run me again."
                ) from None
        except BotoCoreError:
            raise CloudError(f"I couldn't reach S3 to write {REMOVING_KEY} to {bucket}.") from None
        held = read_held(s3, bucket, account)
        if held is None:
            raise CloudError(
                f"{REMOVING_KEY} in {bucket} could not be read back. I changed nothing."
            )
    require_same_install(held.marker, account, region, prefix, bucket)
    if held.marker.cancelling_since:
        raise CloudError(
            f"A cancel of this removal is half done, so I changed nothing. {way_on(held.marker)}"
        )
    if not held.marker.deleting_since:
        busy(held.marker)
    return held, wrote


def busy(found: Marker) -> None:
    """Refuses when a run of `down` recorded a group of changes that has not run out."""
    left = _left(found)
    if left:
        until = datetime.fromisoformat(found.group_at) + LEASE
        raise CloudError(
            f"Another run of down seems to be working on {found.group} since "
            f"{datetime.fromisoformat(found.group_at):%H:%M} UTC. I changed nothing. If none is, "
            f"it runs out at {until:%H:%M} UTC, and then I can go on."
        )


def _left(found: Marker) -> bool:
    if not found.group or not found.group_at:
        return False
    try:
        return datetime.now(UTC) - datetime.fromisoformat(found.group_at) < LEASE
    except ValueError:
        return True


def claim(s3: Any, bucket: str, account: str, held: Held, group: str) -> Held:
    """Records the group about to change something. It fails if the marker is not the one read."""
    return write(s3, bucket, account, held, replace(held.marker, group=group, group_at=_now()))


def release(s3: Any, bucket: str, account: str, held: Held) -> Held:
    return write(s3, bucket, account, held, replace(held.marker, group="", group_at=""))


def begin_deleting(s3: Any, bucket: str, account: str, held: Held) -> Held:
    """Records in the marker that deletion is about to start, before the first object goes. From
    then on the removal can be finished and no longer cancelled."""
    if held.marker.deleting_since:
        return held
    return write(s3, bucket, account, held, replace(held.marker, deleting_since=_now()))


def begin_cancel(s3: Any, bucket: str, account: str, held: Held) -> Held:
    """Records that a cancel has begun, so that one that is interrupted is carried on, and `down`
    and `up` refuse meanwhile. It refuses while a run of `down` is working."""
    if held.marker.cancelling_since:
        return held
    busy(held.marker)
    return write(s3, bucket, account, held, replace(held.marker, cancelling_since=_now()))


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
    held = read_held(s3, bucket, account)
    if held is not None:
        remove(s3, bucket, account, held)


def way_on(found: Marker | None) -> str:
    """How the owner goes on with a removal that was begun: finish it, and undo it while nothing
    has been deleted."""
    if found is not None and found.cancelling_since:
        return "Run `uv run relay-cloud down --cancel` to finish the cancel."
    finish_it = "Run `uv run relay-cloud down` to finish it"
    if found is not None and not found.deleting_since:
        return f"{finish_it}, or `uv run relay-cloud down --cancel` to undo it."
    return f"{finish_it}."
