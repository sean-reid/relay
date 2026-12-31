"""The marker that says a removal began: settings/removing.json in the state bucket.

It is written before the first thing is changed. Every change to it by `down` or `--cancel` is a
conditional write on the ETag that was read, so two writers cannot both win: of a `down` that is
about to start deleting and a cancel, exactly one write lands. If the cancel lands, `cancelled_at`
is set and the next conditional write of `down` fails; if `down` lands, `deleting_since` is set and
the cancel is refused. That is the one thing the files' safety rests on, and it rests on
PutObject's If-Match and If-None-Match, which S3 documents. A delete that names If-Match is only
an advance check: some buckets may refuse the condition, so nothing depends on it.

A write whose answer was lost looks like a refused one to the retry, which finds the ETag changed.
Each run puts a random token and a step count in what it writes, so a marker that holds exactly
what the run meant to write is the run's own write, and it goes on with that marker's ETag.
"""

import json
import secrets
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.settings import REMOVING_KEY
from relay_domain.commandline import from_checkout, relay_command

FORMAT = 1
LOST = (
    "PreconditionFailed",
    "412",
    "ConditionalRequestConflict",
    "NoSuchKey",
    "NoSuchBucket",
    "404",
)
UNSUPPORTED = ("NotImplemented", "InvalidArgument", "MethodNotAllowed", "XNotImplemented")


@dataclass(frozen=True)
class Marker:
    started_at: str
    account: str
    region: str
    name_prefix: str
    things: list[list[str]]
    format: int = FORMAT
    token: str = ""
    step: int = 0
    deleting_since: str = ""
    cancelled_at: str = ""
    settings_off: bool = False
    cli_env: str = ""
    keep_app_key: bool = False
    app_name: str = ""
    app_url: str = ""
    authenticator: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class AppChoice:
    """What the owner chose for the GitHub App's key, and where the App's settings are."""

    keep: bool = False
    name: str = ""
    url: str = ""


@dataclass(frozen=True)
class Held:
    """The marker as it was read, and the ETag every change to it must name."""

    marker: Marker
    etag: str


class MarkerChanged(CloudError):  # noqa: N818
    """The marker is not the one this run read: another run or a cancel wrote or deleted it."""


def new_token() -> str:
    return secrets.token_hex(8)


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
        if _code(error) in ("NoSuchKey", "NoSuchBucket", "404"):
            return None
        raise CloudError(f"I couldn't read {REMOVING_KEY} from {bucket}.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to read {REMOVING_KEY} from {bucket}.") from None
    try:
        return Held(Marker(**json.loads(found["Body"].read())), str(found["ETag"]))
    except (ValueError, TypeError):
        raise CloudError(
            f"{REMOVING_KEY} in {bucket} is not something I wrote, so I can't tell what a removal "
            f"began. I changed nothing. If no `down` is running, delete that one object, "
            f"s3://{bucket}/{REMOVING_KEY}, and run me again. That is safe when no earlier "
            "removal turned anything off or deleted anything. If one did, run `uv run "
            f"{relay_command('cloud up')}` after deleting it."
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


def _put(s3: Any, bucket: str, account: str, marker: Marker, **condition: str) -> Held | None:
    """Writes the marker under a condition. None means the condition failed and the marker is
    not what was written; a marker that is exactly what was written is the write's own, whose
    answer was lost, and its ETag is used."""
    try:
        done = s3.put_object(
            Bucket=bucket,
            Key=REMOVING_KEY,
            Body=_body(marker),
            ContentType="application/json",
            ExpectedBucketOwner=account,
            **condition,
        )
        return Held(marker, str(done["ETag"]))
    except ClientError as error:
        if _code(error) not in (*LOST, "ConditionalRequestConflict"):
            raise CloudError(
                f"I couldn't write {REMOVING_KEY} to {bucket} ({_code(error)}). Check the "
                "profile's S3 access and run me again."
            ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to write {REMOVING_KEY} to {bucket}.") from None
    now = read_held(s3, bucket, account)
    return now if now is not None and now.marker == marker else None


def write(s3: Any, bucket: str, account: str, held: Held, marker: Marker) -> Held:
    """Replaces the marker, only if it is still the one `held` was read from."""
    done = _put(s3, bucket, account, marker, IfMatch=held.etag)
    if done is None:
        raise MarkerChanged(f"{REMOVING_KEY} in {bucket} changed.")
    return done


def create(s3: Any, bucket: str, account: str, marker: Marker) -> Held | None:
    """Writes the marker if there is none, and returns None if there is one."""
    return _put(s3, bucket, account, marker, IfNoneMatch="*")


def start(
    inventory: Inventory,
    account: str,
    region: str,
    prefix: str,
    token: str,
    app: "AppChoice | None" = None,
) -> Marker:
    chosen = app or AppChoice()
    return Marker(
        started_at=_now(),
        account=account,
        region=region,
        name_prefix=prefix,
        things=[[r.type, r.id] for r in inventory.resources],
        token=token,
        step=1,
        cli_env=str(inventory.output("cli_env") or ""),
        keep_app_key=chosen.keep,
        app_name=chosen.name,
        app_url=chosen.url,
    )


def take(
    s3: Any,
    bucket: str,
    account: str,
    region: str,
    prefix: str,
    inventory: Inventory,
    token: str,
    shown: Held | None,
    app: "AppChoice | None" = None,
) -> tuple[Held, bool]:
    """The marker this run goes on with, and whether it wrote one. `down` acts only on exactly the
    marker its confirmed screen showed: none, which is then created, or `shown` with its ETag,
    which is then the one the first claim must name. A marker that was cancelled is taken over
    with a conditional write on that ETag, so it is as if there had been none. Anything else
    that has happened since, a marker that appeared, was cancelled, changed or is gone, fails
    the write, and the owner runs `down` again and sees a new screen."""
    if shown is None:
        made = create(s3, bucket, account, start(inventory, account, region, prefix, token, app))
        if made is None:
            raise MarkerChanged(f"{REMOVING_KEY} in {bucket} appeared.")
        return made, True
    if shown.marker.cancelled_at:
        fresh = start(inventory, account, region, prefix, token, app)
        return write(
            s3,
            bucket,
            account,
            shown,
            replace(
                fresh,
                step=shown.marker.step + 1,
                settings_off=shown.marker.settings_off,
                authenticator=shown.marker.authenticator,
            ),
        ), True
    return shown, False


def record(
    s3: Any, bucket: str, account: str, held: Held, things: list[list[str]], cli_env: str
) -> Held:
    """The ids a removal works on, written to its marker when they were not known at first."""
    marker = replace(
        held.marker,
        things=things,
        cli_env=cli_env,
        token=new_token(),
        step=held.marker.step + 1,
    )
    return write(s3, bucket, account, held, marker)


def claim(s3: Any, bucket: str, account: str, held: Held, token: str, *, deleting: bool) -> Held:
    """Written before each group of changes, and before the first file is deleted with
    `deleting`, which is what a cancel can no longer undo. It fails if the marker is not the one
    this run wrote last."""
    marker = replace(held.marker, token=token, step=held.marker.step + 1, settings_off=True)
    if deleting and not marker.deleting_since:
        marker = replace(marker, deleting_since=_now())
    return write(s3, bucket, account, held, marker)


def cancel(s3: Any, bucket: str, account: str, held: Held, token: str) -> Held:
    return write(
        s3,
        bucket,
        account,
        held,
        replace(held.marker, token=token, step=held.marker.step + 1, cancelled_at=_now()),
    )


def remove(s3: Any, bucket: str, account: str, held: Held) -> None:
    """Deletes the marker. A marker that is gone is success. The condition is asked for and may be
    refused by a bucket that does not take it, then the delete is made without it: the only
    callers run after the destroy has finished or the apply has worked, so nothing here protects
    a file. Without the condition the marker is read and its token and step compared right
    before the delete."""
    for condition in ({"IfMatch": held.etag}, {}):
        if not condition:
            now = read_held(s3, bucket, account)
            if now is None:
                return
            if (now.marker.token, now.marker.step) != (held.marker.token, held.marker.step):
                raise MarkerChanged(f"{REMOVING_KEY} in {bucket} changed.")
        try:
            s3.delete_object(
                Bucket=bucket, Key=REMOVING_KEY, ExpectedBucketOwner=account, **condition
            )
            return
        except ClientError as error:
            code = _code(error)
            if code in ("NoSuchKey", "404"):
                return
            if code in LOST:
                if read_held(s3, bucket, account) is None:
                    return
                raise MarkerChanged(f"{REMOVING_KEY} in {bucket} changed.") from None
            if code not in UNSUPPORTED or not condition:
                raise CloudError(
                    f"I couldn't delete {REMOVING_KEY} from {bucket} ({code}), and `up` refuses "
                    "while it is there. Run me again, or delete it yourself."
                ) from None
        except BotoCoreError:
            raise CloudError(
                f"I couldn't reach S3 to delete {REMOVING_KEY} from {bucket}. Run me again."
            ) from None


def finish(s3: Any, bucket: str, account: str) -> None:
    """Deletes the marker as the last step of a removal that left the platform's state empty, so
    that `up` can set the install up again. A marker already gone is as good."""
    held = read_held(s3, bucket, account)
    if held is not None:
        remove(s3, bucket, account, held)


def require_recorded(found: Marker, inventory: Inventory) -> None:
    """On a run that continues a removal, everything the state still records was recorded when
    the removal began. Anything else was added since, and is not this removal's to delete."""
    began = {(kind, ident) for kind, ident in found.things}
    added = sorted(r.address for r in inventory.resources if (r.type, r.id) not in began)
    if added:
        raise CloudError(
            f"The platform state records {', '.join(added[:5])}, which was not there when this "
            f"removal began on {found.started_at[:10]}. Something was added to the state since, "
            "so I won't delete it. I changed nothing. Take it out of the state or put it back "
            "where it came from, and run me again."
        )


CANCELLED = (
    f"Run `{from_checkout('cloud up')}` to put back what it turned off, or `{from_checkout('cloud down')}` "
    "to remove the install after all."
)
CANCELLED_IN_A_STACK = (
    f"The cancel did not finish. Run `{from_checkout('cloud down')} --cancel` once more."
)


def way_on(found: Marker | None, stack: bool = False) -> str:
    """How the owner goes on with a removal that was begun: finish it, and until deleting begins,
    cancel it."""
    finish_it = f"Run `{from_checkout('cloud down')}` to finish it"
    if found is not None and found.cancelled_at:
        return CANCELLED_IN_A_STACK if stack else CANCELLED
    if found is not None and not found.deleting_since:
        return f"{finish_it}, or `{from_checkout('cloud down')} --cancel` to cancel it."
    return f"{finish_it}."
