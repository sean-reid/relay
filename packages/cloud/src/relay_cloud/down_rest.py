"""The end of a removal, once the platform is gone from the state: the keys outside the state,
this install's files on the computer, the check of what is left in AWS, and the state bucket
last. Each step does what is still there to do, so a run that stopped anywhere is run again.

The state bucket goes in three parts, so that a rerun finds its way after any of them: every
object but the settings and the marker; the settings; the marker; then the bucket. While the
marker is there it says whose removal this is. With no marker and an empty bucket of the derived
name there is nothing left to say, and the bucket is deleted."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import down_check, down_params, emptying, envfile
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.layout import Layout
from relay_cloud.prompts import say
from relay_cloud.removal import Marker
from relay_cloud.settings import KEY, REMOVING_KEY

LOGOUT = "uv run agentctl logout"
GITHUB_APPS = "https://github.com/settings/apps"


@dataclass(frozen=True)
class Target:
    connection: Connection
    account: str
    prefix: str
    bucket: str
    base: Path

    @property
    def region(self) -> str:
        return self.connection.region

    @property
    def tag(self) -> str:
        return f"{self.account}-{self.region}-{self.prefix}"

    @property
    def root(self) -> Path:
        return Layout.for_target(self.base, self.account, self.region, self.prefix).root


def _files(target: Target, marker: Marker) -> None:
    gone, left = envfile.remove(marker.cli_env, target.base, target.tag)
    for path in gone:
        say(f"Removed {path}.")
    for path in left:
        say(f"Left {path} alone: it is not the settings this install printed.")


def _delete_bucket(target: Target) -> None:
    s3 = target.connection.client("s3")
    try:
        s3.delete_bucket(Bucket=target.bucket, ExpectedBucketOwner=target.account)
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code"))
        if code not in down_check.GONE:
            raise CloudError(
                f"S3 would not delete the state bucket {target.bucket} ({code}). Everything else "
                "is removed. Run me again."
            ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach S3 to delete {target.bucket} ({type(error).__name__}). Run me again."
        ) from None


def _bucket(target: Target, stop: Callable[[str], None]) -> None:
    """Every object but the settings and the marker, then the settings, then the marker."""
    s3 = target.connection.client("s3")
    say(f"Deleting the state bucket {target.bucket}, last.")
    emptying.empty(s3, target.bucket, target.account, frozenset({KEY, REMOVING_KEY}))
    stop("objects")
    emptying.empty(s3, target.bucket, target.account, frozenset({REMOVING_KEY}))
    stop("settings")
    emptying.empty(s3, target.bucket, target.account)
    stop("marker")
    _delete_bucket(target)
    stop("bucket")


def _local(target: Target) -> None:
    root = target.root
    if root.is_symlink():
        root.unlink()
    elif root.exists():
        shutil.rmtree(root)
        say(f"Removed {root}.")


def _still_there(target: Target) -> bool:
    s3 = target.connection.client("s3")
    return down_check.present(
        lambda: s3.head_bucket(Bucket=target.bucket, ExpectedBucketOwner=target.account)
    )


def _closing(target: Target, kinds: int, marker: Marker | None) -> None:
    say("")
    say(
        f"Removed. I checked {kinds} kinds of thing in account {target.account} and found "
        "nothing left."
    )
    if marker is not None and marker.app_url:
        which = f"The GitHub App '{marker.app_name}'" if marker.app_name else "The GitHub App"
        say(
            f'{which} is still on GitHub. To delete it, or to make a new key for "Use an App I '
            f'already have", open {marker.app_url}'
        )
        if marker.keep_app_key:
            say("Its key is still in Parameter Store, so the next relay-cloud up reuses it.")
    say(f"Your sign-in on this computer is still saved. Run `{LOGOUT}` to remove it.")


def finish(target: Target, marker: Marker, stop: Callable[[str], None]) -> bool:
    """True when the check found nothing left and the state bucket is gone."""
    ssm = target.connection.client("ssm")
    say("Removing the keys that are not in the platform's state.")
    removed = down_params.remove(ssm, marker.keep_app_key)
    say(f"Removed {len(removed)} parameter{'' if len(removed) == 1 else 's'} from Parameter Store.")
    stop("parameters")
    _files(target, marker)
    stop("files")
    found = down_check.look(
        target.connection, target.account, target.prefix, marker.things, marker.keep_app_key
    )
    if not found.clean:
        say("")
        say(f"Not clean. Still in account {target.account}: {'; '.join(found.left)}.")
        say(
            f"I kept the state bucket {target.bucket}. Run `uv run relay-cloud down` again "
            "when they are gone."
        )
        return False
    stop("checked")
    _bucket(target, stop)
    if _still_there(target):
        say("")
        say(f"Not clean. The state bucket {target.bucket} is still there. Run me again.")
        return False
    _local(target)
    _closing(target, found.kinds + 1, marker)
    return True


def is_empty(s3: Any, bucket: str, account: str) -> bool:
    """No object, version, delete marker or unfinished upload."""
    found = s3.list_object_versions(Bucket=bucket, MaxKeys=1, ExpectedBucketOwner=account)
    uploads = s3.list_multipart_uploads(Bucket=bucket, MaxUploads=1, ExpectedBucketOwner=account)
    return not (found.get("Versions") or found.get("DeleteMarkers") or uploads.get("Uploads"))


def finish_empty(target: Target, stop: Callable[[str], None]) -> bool:
    """A bucket of the derived name that holds nothing: the last part of a removal that stopped
    after its marker was deleted."""
    s3 = target.connection.client("s3")
    say(f"The state bucket {target.bucket} is empty. Deleting it.")
    emptying.empty(s3, target.bucket, target.account)
    _delete_bucket(target)
    stop("bucket")
    return _clean_up(target)


def finish_local(target: Target) -> bool:
    """The state bucket is gone and this install's files are not."""
    return _clean_up(target)


def _clean_up(target: Target) -> bool:
    found = down_check.look(target.connection, target.account, target.prefix, [], True)
    if not found.clean or _still_there(target):
        say("")
        say(f"Not clean. Still in account {target.account}: {'; '.join(found.left)}.")
        return False
    _local(target)
    _closing(target, found.kinds + 1, None)
    return True
