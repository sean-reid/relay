"""Who looks after an install in the state bucket: `up`, or the owner's own Terraform or OpenTofu
stack through `module`. One conditional object, settings/owner.json, holds the claim, so two runs
that start at once cannot both win. What `up` leaves behind (its settings file) is checked first,
so an install made before the object existed is `up`'s, and nothing a stack's claim says can take
it away.

`update` and `down` call refuse_if_a_stack_owns before they change anything."""

import json
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

KEY = "settings/owner.json"
UP_SETTINGS = "settings/platform.json"
UP_STATE = "platform/terraform.tfstate"
MODULE_RECORD = "settings/module.json"
UP, MODULE = "up", "module"
ABSENT = {"NoSuchKey", "NoSuchBucket", "404"}
LOST_RACE = {"PreconditionFailed", "ConditionalRequestConflict"}


def _read(s3: Any, bucket: str, account: str, key: str) -> bytes | None:
    try:
        body = s3.get_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account)["Body"].read()
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ABSENT:
            return None
        raise CloudError(
            f"I couldn't read {key} from {bucket}. Check the profile's S3 access."
        ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to read {key} from {bucket}.") from None
    return bytes(body)


def _there(s3: Any, bucket: str, account: str, key: str) -> bool:
    return _read(s3, bucket, account, key) is not None


def owner_of(s3: Any, bucket: str, account: str) -> str | None:
    """`up`, `module` or None. What `up` left behind comes first, then the claim, then the
    record `module` made."""
    if _there(s3, bucket, account, UP_SETTINGS):
        return UP
    marked = _read(s3, bucket, account, KEY)
    if marked is not None:
        try:
            who = json.loads(marked).get("owner")
        except (ValueError, AttributeError):
            who = None
        if who not in (UP, MODULE):
            raise CloudError(
                f"{KEY} in {bucket} is not something I wrote. I changed nothing. Look at it, "
                f"and if it is stale delete s3://{bucket}/{KEY}."
            )
        return str(who)
    if _there(s3, bucket, account, MODULE_RECORD):
        return MODULE
    return None


def _started_only(s3: Any, bucket: str, account: str, who: str) -> bool:
    """A claim with nothing behind it: the run that made it stopped before it wrote anything."""
    if who == UP:
        return not (
            _there(s3, bucket, account, UP_SETTINGS) or _there(s3, bucket, account, UP_STATE)
        )
    return not _there(s3, bucket, account, MODULE_RECORD)


def _belongs(s3: Any, bucket: str, account: str, who: str, command: str) -> CloudError:
    other = "module" if who == UP else "up"
    if _started_only(s3, bucket, account, who):
        return CloudError(
            f"`{who}` started on the state bucket {bucket} and did not finish. Run `{who}` again. "
            f"If it is not running any more and you want `{other}` here instead, delete "
            f"s3://{bucket}/{KEY} and run `{command}` again. I changed nothing."
        )
    if who == MODULE and command == "down":
        return CloudError(
            f"The state bucket {bucket} holds a record from `relay-cloud module`, so this install "
            "belongs to your own Terraform or OpenTofu stack, and `down` does not remove it yet. "
            "To remove it by hand, take the block out of your stack and apply. That stops at "
            "prevent_destroy on the table, the inputs, evidence and reports buckets and the "
            "worker's data volume, and at the deletion protection on the table and the user "
            "pool, which you turn off first. It leaves the keys under /relay/secrets/ in "
            f"Parameter Store, the state bucket {bucket} and the files under ~/.relay. "
            "I changed nothing."
        )
    if who == MODULE:
        return CloudError(
            f"The state bucket {bucket} holds a record from `relay-cloud module`, so this "
            "install belongs to your own Terraform or OpenTofu stack. I changed nothing. Change "
            f"it there, or use another --name-prefix for one that `{command}` looks after."
        )
    return CloudError(
        f"The state bucket {bucket} belongs to an install `up` set up, and `{command}` is for "
        "an install in your own Terraform or OpenTofu stack. I changed nothing. Use `up` for "
        "it, or another --name-prefix for one in your own stack."
    )


def refuse_if_a_stack_owns(s3: Any, bucket: str, account: str, command: str) -> None:
    """For `up`, `update` and `down`: stop, before any change, when the owner's own stack looks
    after the install in this bucket."""
    if owner_of(s3, bucket, account) == MODULE:
        raise _belongs(s3, bucket, account, MODULE, command)


def refuse_if_up_owns(s3: Any, bucket: str, account: str, command: str) -> None:
    if owner_of(s3, bucket, account) == UP:
        raise _belongs(s3, bucket, account, UP, command)


def _refuse_the_other(s3: Any, bucket: str, account: str, who: str, command: str) -> None:
    held = owner_of(s3, bucket, account)
    if held not in (who, None):
        raise _belongs(s3, bucket, account, held, command)


def claim(s3: Any, bucket: str, account: str, who: str, command: str) -> None:
    """Takes the install for `who`. A second claim by the same one is fine, and by the other is
    refused, before the write and again after it, so that neither a lost answer nor a race with
    what `up` writes can leave both."""
    _refuse_the_other(s3, bucket, account, who, command)
    created = False
    try:
        s3.put_object(
            Bucket=bucket,
            Key=KEY,
            Body=json.dumps({"owner": who}).encode(),
            ContentType="application/json",
            ExpectedBucketOwner=account,
            IfNoneMatch="*",
        )
        created = True
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") not in LOST_RACE:
            raise CloudError(
                f"I couldn't write {KEY} to {bucket}. Check the profile's S3 access and run me "
                "again."
            ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to write {KEY} to {bucket}.") from None
    try:
        _refuse_the_other(s3, bucket, account, who, command)
    except CloudError:
        if created:
            s3.delete_object(Bucket=bucket, Key=KEY, ExpectedBucketOwner=account)
        raise
