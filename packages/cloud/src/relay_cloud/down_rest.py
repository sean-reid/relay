"""The end of a removal, once the platform is gone from the state: the keys outside the state,
this install's files on the computer, the check of what is left in AWS, and the state bucket
last. Each step does what is still there to do, so a run that stopped anywhere is run again.

Every part writes a claim to the marker first, which fails if another run or an `up` has gone on
since this run read it, so a run that waited cannot delete what a later install made. While the
marker is there `up` refuses. The bucket goes in parts: everything but the state, the settings
and the marker; the state, oldest version first, so that a cut leaves the empty state or none;
the settings; the marker; then the bucket. Once the marker is gone nothing is emptied: the bucket
is deleted only if it is empty, and a bucket that is not is left."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import down_check, down_params, emptying, envfile, removal
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.layout import Layout
from relay_cloud.prompts import say
from relay_cloud.removal import Held, Marker
from relay_cloud.settings import KEY, REMOVING_KEY, STATE_KEY
from relay_domain.commandline import from_checkout, relay_command

LOGOUT = from_checkout("logout")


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


class _Claim:
    def __init__(self, target: Target, held: Held) -> None:
        self.target, self.held, self.token = target, held, removal.new_token()

    def next(self) -> None:
        t = self.target
        self.held = removal.claim(
            t.connection.client("s3"), t.bucket, t.account, self.held, self.token, deleting=True
        )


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
        if code == "BucketNotEmpty":
            raise CloudError(
                f"The state bucket {target.bucket} is not empty. I left it and everything in it."
            ) from None
        if code not in down_check.GONE:
            raise CloudError(
                f"S3 would not delete the state bucket {target.bucket} ({code}). Everything else "
                "is removed. Run me again."
            ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach S3 to delete {target.bucket} ({type(error).__name__}). Run me again."
        ) from None


def _bucket(target: Target, claim: _Claim, stop: Callable[[str], None]) -> None:
    s3 = target.connection.client("s3")
    name, account = target.bucket, target.account
    say(f"Deleting the state bucket {name}, last.")
    claim.next()
    emptying.empty(s3, name, account, frozenset({STATE_KEY, KEY, REMOVING_KEY}))
    stop("objects")
    for key, step in ((STATE_KEY, "state"), (KEY, "settings"), (REMOVING_KEY, "marker")):
        claim.next()
        emptying.delete_versions_current_last(s3, name, account, key)
        stop(step)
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


def _app(marker: Marker) -> None:
    if marker.app_url:
        which = f"The GitHub App '{marker.app_name}'" if marker.app_name else "The GitHub App"
        say(
            f'{which} is still on GitHub. To delete it, or to make a new key for "Use an App I '
            f'already have", open {marker.app_url}'
        )
        if marker.keep_app_key:
            say(
                f"Its key is still in Parameter Store, so the next {relay_command('cloud up')} reuses it."
            )


def _closing(target: Target, kinds: int, marker: Marker) -> None:
    say("")
    say(
        f"Removed. I checked {kinds} kinds of thing in account {target.account} and found "
        "nothing left."
    )
    if any(kind == "aws_acm_certificate" for kind, _ in marker.things):
        say(
            "Remove the two DNS records you added for the dashboard's host name at your DNS "
            "host: the certificate's validation record and the CNAME to CloudFront. I can't "
            "reach them."
        )
    say(f"Your sign-in on this computer is still saved. Run `{LOGOUT}` to remove it.")


def finish(target: Target, held: Held, stop: Callable[[str], None]) -> bool:
    """True when the check found nothing left and the state bucket is gone."""
    try:
        return _finish(target, held, stop)
    except removal.MarkerChanged:
        raise CloudError(
            "The removal marker changed while I was finishing: another run of down, or an `up`, "
            "has gone on from here, so I stopped before deleting anything more. Run "
            f"`{from_checkout('cloud down')}` again to see what is left."
        ) from None


def _finish(target: Target, held: Held, stop: Callable[[str], None]) -> bool:
    marker = held.marker
    claim = _Claim(target, held)
    ssm = target.connection.client("ssm")
    say("Removing the keys that are not in the platform's state.")
    claim.next()
    removed = down_params.remove(ssm, marker.keep_app_key)
    count = len(removed.gone)
    say(f"Removed {count} parameter{'' if count == 1 else 's'} from Parameter Store.")
    stop("parameters")
    claim.next()
    _files(target, marker)
    stop("files")
    if removed.foreign:
        claim.next()
        _local(target)
        stop("local")
        say("")
        say(removed.refusal())
        return False
    found = down_check.look(
        target.connection, target.account, target.prefix, marker.things, marker.keep_app_key
    )
    if not found.clean:
        say("")
        say(f"Not clean. Still in account {target.account}: {'; '.join(found.left)}.")
        say(
            f"I kept the state bucket {target.bucket}. Delete what is listed, and run "
            f"`{from_checkout('cloud down')}` again."
        )
        return False
    stop("checked")
    claim.next()
    _local(target)
    stop("local")
    _app(marker)
    _bucket(target, claim, stop)
    if _still_there(target):
        say("")
        say(f"Not clean. The state bucket {target.bucket} is still there. Run me again.")
        return False
    _closing(target, found.kinds + 1, marker)
    return True


def is_empty(s3: Any, bucket: str, account: str) -> bool:
    """No object, version, delete marker or unfinished upload."""
    found = s3.list_object_versions(Bucket=bucket, MaxKeys=1, ExpectedBucketOwner=account)
    uploads = s3.list_multipart_uploads(Bucket=bucket, MaxUploads=1, ExpectedBucketOwner=account)
    return not (found.get("Versions") or found.get("DeleteMarkers") or uploads.get("Uploads"))


def describe_rest(target: Target, bucket_exists: bool) -> str:
    """What a rerun finds when the marker is gone: the end of a removal that stopped, or an `up`
    that has just begun. Only the owner's number says no `up` is running."""
    if bucket_exists:
        return (
            f"The state bucket {target.bucket} is empty and has no removal marker. It looks like "
            "the end of a removal that stopped. If no `up` is running, this run deletes it. It "
            "does not empty anything: S3 refuses to delete a bucket that holds something."
        )
    return (
        f"There is no state bucket {target.bucket}, and the folder {target.root} is still here. "
        "It looks like what a removal that stopped left. If no `up` is running, this run "
        "deletes the folder."
    )


def delete_empty_bucket(target: Target) -> bool:
    """True only when the bucket is gone. One that holds anything is left."""
    _delete_bucket(target)
    if _still_there(target):
        say(f"The state bucket {target.bucket} is still there. I left it.")
        return False
    say(f"Deleted the empty state bucket {target.bucket}.")
    return True


def delete_folder(target: Target) -> bool:
    _local(target)
    return not target.root.exists()
