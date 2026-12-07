"""The state bucket: its name, and whether one that already exists is safe to keep state in."""

import hashlib
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

ABSENT = {"404", "NoSuchBucket", "NotFound"}
PUBLIC_BLOCK = ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets")


def name_for(account: str, region: str, prefix: str) -> str:
    digest = hashlib.sha256(f"{account}:{region}:{prefix}".encode()).hexdigest()[:12]
    return f"relay-tfstate-{digest}"


@dataclass(frozen=True)
class BucketState:
    name: str
    exists: bool
    problems: list[str] = field(default_factory=list)


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _versioning(s3: Any, name: str, account: str) -> list[str]:
    status = s3.get_bucket_versioning(Bucket=name, ExpectedBucketOwner=account).get("Status")
    return [] if status == "Enabled" else ["versioning is not enabled"]


def _encryption(s3: Any, name: str, account: str) -> list[str]:
    try:
        rules = s3.get_bucket_encryption(Bucket=name, ExpectedBucketOwner=account)[
            "ServerSideEncryptionConfiguration"
        ]["Rules"]
    except ClientError as error:
        if _code(error) == "ServerSideEncryptionConfigurationNotFoundError":
            return ["default encryption is not set"]
        raise
    return [] if rules else ["default encryption is not set"]


def _public_block(s3: Any, name: str, account: str) -> list[str]:
    try:
        block = s3.get_public_access_block(Bucket=name, ExpectedBucketOwner=account)[
            "PublicAccessBlockConfiguration"
        ]
    except ClientError as error:
        if _code(error) == "NoSuchPublicAccessBlockConfiguration":
            return ["the public access block is not set"]
        raise
    off = [setting for setting in PUBLIC_BLOCK if not block.get(setting)]
    return [f"the public access block leaves {', '.join(off)} off"] if off else []


def inspect(s3: Any, name: str, account: str) -> BucketState:
    """Read-only. A bucket that exists must be this account's, versioned, encrypted and private."""
    try:
        s3.head_bucket(Bucket=name, ExpectedBucketOwner=account)
    except ClientError as error:
        if _code(error) in ABSENT:
            return BucketState(name, exists=False)
        raise CloudError(
            f"The state bucket name {name} is taken, and the bucket is not in this account "
            f"(S3 answered {_code(error) or 'an error'}). I changed nothing. "
            "Use another --name-prefix, or check that the profile is the account you meant."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach S3 to look for {name}: {type(error).__name__}."
        ) from None
    problems: list[str] = []
    try:
        for check in (_versioning, _encryption, _public_block):
            problems += check(s3, name, account)
    except (ClientError, BotoCoreError) as error:
        raise CloudError(
            f"I couldn't read the settings of the state bucket {name}: "
            f"{_code(error) if isinstance(error, ClientError) else type(error).__name__}. "
            "Allow the profile to read the bucket's configuration and run me again."
        ) from None
    return BucketState(name, exists=True, problems=problems)


def location(s3: Any, name: str, account: str) -> str:
    """The region the bucket is in. S3 leaves the constraint empty for us-east-1 and calls the
    old Ireland region EU."""
    try:
        found = s3.get_bucket_location(Bucket=name, ExpectedBucketOwner=account)
    except (ClientError, BotoCoreError) as error:
        raise CloudError(
            f"I couldn't read which region the state bucket {name} is in: "
            f"{_code(error) if isinstance(error, ClientError) else type(error).__name__}."
        ) from None
    constraint = found.get("LocationConstraint") or "us-east-1"
    return "eu-west-1" if constraint == "EU" else str(constraint)


def require_safe(state: BucketState) -> None:
    if state.problems:
        raise CloudError(
            f"The state bucket {state.name} exists, and {'; '.join(state.problems)}. "
            "I won't keep state in it. I changed nothing: fix those settings, or remove the "
            "bucket if it is empty, and run me again."
        )
