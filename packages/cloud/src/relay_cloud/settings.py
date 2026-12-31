"""The answers this command was run with, kept in the state bucket so the next run (or another
laptop) starts from them. It holds no secret."""

import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.advice import DEFAULT_DAILY_LIMIT, Scope
from relay_cloud.errors import CloudError

KEY = "settings/platform.json"
STATE_KEY = "platform/terraform.tfstate"
REMOVING_KEY = "settings/removing.json"
MARKER = "relay-cloud"
DEFAULT_HOURLY_LIMIT = 10


@dataclass(frozen=True)
class Settings:
    account: str
    region: str
    name_prefix: str
    owner_email: str
    month_limit_usd: str
    worker_enabled: bool = False
    worker_release: str = ""
    worker_zone: str = ""
    dashboard_domain: str = ""
    dashboard_domain_live: bool = False
    worker_instance_type: str = ""
    worker_data_volume_gb: int = 0
    advice_repositories: list[str] = field(default_factory=list)
    broker_hourly_limit: int = DEFAULT_HOURLY_LIMIT
    advice_all_repositories: bool = False
    advice_excluded: list[str] = field(default_factory=list)
    advice_daily_limit: int = DEFAULT_DAILY_LIMIT
    created_by: str = MARKER
    format: int = 1

    @property
    def advice_scope(self) -> Scope:
        return Scope(
            self.advice_all_repositories, tuple(self.advice_excluded), self.advice_daily_limit
        )

    def with_scope(self, scope: Scope) -> "Settings":
        return replace(
            self,
            advice_all_repositories=scope.all_repositories,
            advice_excluded=list(scope.excluded),
            advice_daily_limit=scope.daily_limit,
        )


def get_json(s3: Any, bucket: str, key: str, account: str) -> Any | None:
    """The JSON document at the key, or None when there is none."""
    try:
        body = s3.get_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account)["Body"].read()
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "NoSuchBucket", "404"):
            return None
        raise CloudError(
            f"I couldn't read {key} from {bucket}. Check the profile's S3 access."
        ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to read {key} from {bucket}.") from None
    try:
        document = json.loads(body)
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise CloudError(
            f"{key} in {bucket} is not something I wrote. I changed nothing. "
            "Look at it, and remove it if it is stale."
        )
    return document


class AlreadyThereError(Exception):
    """The document was written first by someone else."""


def put_json(
    s3: Any,
    bucket: str,
    key: str,
    account: str,
    document: dict[str, Any],
    *,
    only_new: bool = False,
) -> None:
    body = json.dumps(document, indent=2, sort_keys=True).encode() + b"\n"
    options = {"IfNoneMatch": "*"} if only_new else {}
    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
            ExpectedBucketOwner=account,
            **options,
        )
    except ClientError as error:
        if only_new and error.response.get("Error", {}).get("Code") in (
            "PreconditionFailed",
            "ConditionalRequestConflict",
        ):
            raise AlreadyThereError from None
        raise CloudError(
            f"I couldn't write {key} to {bucket}. Check the profile's S3 access and run me again."
        ) from None
    except BotoCoreError:
        raise CloudError(
            f"I couldn't write {key} to {bucket}. Check the profile's S3 access and run me again."
        ) from None


def read(s3: Any, bucket: str, account: str) -> Settings | None:
    found = get_json(s3, bucket, KEY, account)
    if found is None:
        return None
    try:
        return Settings(**found)
    except TypeError:
        raise CloudError(
            f"{KEY} in {bucket} is not something I wrote. I changed nothing. "
            "Look at it, and remove it if it is stale."
        ) from None


def write(s3: Any, bucket: str, settings: Settings) -> None:
    document = asdict(settings)
    if settings.broker_hourly_limit == DEFAULT_HOURLY_LIMIT:
        del document["broker_hourly_limit"]
    for name, unset in (
        ("advice_all_repositories", False),
        ("advice_excluded", []),
        ("advice_daily_limit", DEFAULT_DAILY_LIMIT),
    ):
        if document[name] == unset:
            del document[name]
    put_json(s3, bucket, KEY, settings.account, document)


def state_text(s3: Any, bucket: str, account: str) -> str | None:
    """The platform state's text when there is one."""
    try:
        return str(
            s3.get_object(Bucket=bucket, Key=STATE_KEY, ExpectedBucketOwner=account)["Body"]
            .read()
            .decode()
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise CloudError(f"I couldn't read the platform state in {bucket}.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to read the platform state in {bucket}.") from None


def removal_started(s3: Any, bucket: str, account: str) -> bool:
    """Whether a removal of this install has begun, which `down` marks before it changes anything."""
    try:
        s3.head_object(Bucket=bucket, Key=REMOVING_KEY, ExpectedBucketOwner=account)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
            return False
        raise CloudError(f"I couldn't look for {REMOVING_KEY} in {bucket}.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to look for {REMOVING_KEY} in {bucket}.") from None
    return True
