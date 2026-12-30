"""What `module` settled on, kept in the state bucket as settings/module.json, so that running it
again prints the same block and `finish` knows where to look. It holds everything the block is
made from, and no secret."""

from dataclasses import asdict, dataclass, fields
from typing import Any

from relay_cloud import settings
from relay_cloud.errors import CloudError
from relay_cloud.provider_key import PARAMETER
from relay_cloud.release import SHA

KEY = "settings/module.json"
ARTIFACT = {"s3_bucket", "s3_key", "s3_object_version"}


@dataclass(frozen=True)
class Record:
    account: str
    region: str
    name_prefix: str
    owner_email: str
    month_limit_usd: str
    controller_principal_arn: str
    state_bucket: str
    release: str
    zone: str
    instance_type: str
    data_volume_gb: int
    budget_usd: int
    lifecycle_schedule_enabled: bool
    api_artifact: dict[str, str]
    broker_artifact: dict[str, str]
    created_by: str = settings.MARKER
    format: int = 1


def _unreadable(bucket: str, why: str) -> CloudError:
    return CloudError(
        f"{KEY} in {bucket} is not something I wrote ({why}). I changed nothing. If your "
        "stack has applied the block, restore the file from the bucket's version history, "
        f"since the bucket is versioned. If not, {start_over(bucket)[0].lower()}"
        f"{start_over(bucket)[1:]}"
    )


def _artifact(found: Any, bucket: str, name: str) -> None:
    if (
        not isinstance(found, dict)
        or set(found) != ARTIFACT
        or not all(isinstance(value, str) and value for value in found.values())
    ):
        raise _unreadable(bucket, f"{name} is not a package location")
    if found["s3_bucket"] != bucket:
        raise _unreadable(bucket, f"{name} names another bucket")


def parse(found: Any, bucket: str, target: tuple[str, str, str]) -> Record:
    """The record, when the document is exactly one this command wrote for this account, region
    and prefix, and the bucket it was found in."""
    if not isinstance(found, dict):
        raise _unreadable(bucket, "it is not an object")
    wanted = {field.name: field.type for field in fields(Record)}
    if set(found) != set(wanted):
        raise _unreadable(bucket, "its fields are not the ones expected")
    for name, kind in wanted.items():
        value = found[name]
        if kind in (str, int, bool) and type(value) is not kind:
            raise _unreadable(bucket, f"{name} has the wrong type")
    _artifact(found["api_artifact"], bucket, "api_artifact")
    _artifact(found["broker_artifact"], bucket, "broker_artifact")
    record = Record(**found)
    if record.created_by != settings.MARKER or record.format != 1:
        raise _unreadable(bucket, "another program or version made it")
    if not SHA.match(record.release):
        raise _unreadable(bucket, "release is not a commit")
    if (record.account, record.region, record.name_prefix) != target:
        raise _unreadable(bucket, "it is for another account, region or prefix")
    if record.state_bucket != bucket:
        raise _unreadable(bucket, "it is for another bucket")
    return record


def read(s3: Any, bucket: str, target: tuple[str, str, str]) -> Record | None:
    found = settings.get_json(s3, bucket, KEY, target[0])
    return None if found is None else parse(found, bucket, target)


def exists(s3: Any, bucket: str, account: str) -> bool:
    return settings.get_json(s3, bucket, KEY, account) is not None


def write(s3: Any, record: Record) -> Record:
    """Writes the record if there is none. When another run wrote one first, the record that
    stands comes back, and the caller says whether it is the same."""
    try:
        settings.put_json(
            s3, record.state_bucket, KEY, record.account, asdict(record), only_new=True
        )
    except settings.AlreadyThereError:
        target = (record.account, record.region, record.name_prefix)
        held = read(s3, record.state_bucket, target)
        assert held is not None
        return held
    return record


def overwrite(s3: Any, record: Record) -> None:
    settings.put_json(s3, record.state_bucket, KEY, record.account, asdict(record))


def start_over(bucket: str) -> str:
    """What to do to start over: the record is not all the command leaves behind."""
    return (
        f"To start over, delete {KEY} and settings/owner.json from the bucket {bucket}, and the "
        f"parameter {PARAMETER} in Parameter Store, then run me again. Do that only while nothing "
        "of the install is in the account."
    )
