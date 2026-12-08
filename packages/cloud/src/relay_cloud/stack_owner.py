"""Who looks after an install in the state bucket: `up`, or the owner's own Terraform or OpenTofu
stack through `module`. One conditional object, settings/owner.json, holds the answer, so two runs
that start at once cannot both win. An install `up` made before the object existed is `up`'s by
its settings file, and one `module` recorded is the stack's by its record.

`update` and `down` call refuse_if_a_stack_owns before they change anything."""

import json
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

KEY = "settings/owner.json"
UP_SETTINGS = "settings/platform.json"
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


def owner_of(s3: Any, bucket: str, account: str) -> str | None:
    """`up`, `module` or None, from the object, and failing that from what each command leaves."""
    marked = _read(s3, bucket, account, KEY)
    if marked is not None:
        try:
            who = json.loads(marked).get("owner")
        except (ValueError, AttributeError):
            who = None
        if who not in (UP, MODULE):
            raise CloudError(
                f"{KEY} in {bucket} is not something I wrote. I changed nothing. Look at it, "
                "and remove it if it is stale."
            )
        return str(who)
    if _read(s3, bucket, account, UP_SETTINGS) is not None:
        return UP
    if _read(s3, bucket, account, MODULE_RECORD) is not None:
        return MODULE
    return None


def _belongs(who: str, command: str, bucket: str) -> CloudError:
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
        raise _belongs(MODULE, command, bucket)


def refuse_if_up_owns(s3: Any, bucket: str, account: str, command: str) -> None:
    if owner_of(s3, bucket, account) == UP:
        raise _belongs(UP, command, bucket)


def claim(s3: Any, bucket: str, account: str, who: str, command: str) -> None:
    """Takes the install for `who`, once. A second claim by the same one is fine; by the other
    is refused."""
    try:
        s3.put_object(
            Bucket=bucket,
            Key=KEY,
            Body=json.dumps({"owner": who}).encode(),
            ContentType="application/json",
            ExpectedBucketOwner=account,
            IfNoneMatch="*",
        )
        if who == MODULE and _read(s3, bucket, account, UP_SETTINGS) is not None:
            s3.delete_object(Bucket=bucket, Key=KEY, ExpectedBucketOwner=account)
            raise _belongs(UP, command, bucket)
        return
    except CloudError:
        raise
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") not in LOST_RACE:
            raise CloudError(
                f"I couldn't write {KEY} to {bucket}. Check the profile's S3 access and run me "
                "again."
            ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach S3 to write {KEY} to {bucket}.") from None
    held = owner_of(s3, bucket, account)
    if held not in (who, None):
        raise _belongs(str(held), command, bucket)
