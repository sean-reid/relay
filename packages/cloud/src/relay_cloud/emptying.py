"""Emptying a bucket the verified state records: every object version, every delete marker and
every unfinished multipart upload. The bucket itself is left for the destroy."""

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

BATCH = 1000
ABSENT = {"NoSuchBucket", "404", "NotFound"}


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "an error")


def _delete(s3: Any, bucket: str, account: str, keys: list[dict[str, str]]) -> None:
    for start in range(0, len(keys), BATCH):
        done = s3.delete_objects(
            Bucket=bucket,
            Delete={"Objects": keys[start : start + BATCH], "Quiet": True},
            ExpectedBucketOwner=account,
        )
        if done.get("Errors"):
            first = done["Errors"][0]
            raise CloudError(
                f"S3 would not delete {first.get('Key')} from {bucket} "
                f"({first.get('Code')}). Nothing else was deleted after it. Fix the cause and "
                "run me again."
            )


def empty(s3: Any, bucket: str, account: str, keep: frozenset[str] = frozenset()) -> int:
    """How many versions and markers were deleted, leaving every version of the keys in `keep`.
    A bucket that is gone has none."""
    deleted = 0
    try:
        after: dict[str, str] = {}
        while True:
            page = s3.list_object_versions(
                Bucket=bucket, MaxKeys=BATCH, ExpectedBucketOwner=account, **after
            )
            found = [
                {"Key": item["Key"], "VersionId": item["VersionId"]}
                for item in (*page.get("Versions", []), *page.get("DeleteMarkers", []))
                if item["Key"] not in keep
            ]
            if found:
                _delete(s3, bucket, account, found)
                deleted += len(found)
                after = {}
            elif page.get("IsTruncated"):
                after = {
                    "KeyMarker": page["NextKeyMarker"],
                    "VersionIdMarker": page["NextVersionIdMarker"],
                }
            else:
                break
        while True:
            page = s3.list_multipart_uploads(Bucket=bucket, ExpectedBucketOwner=account)
            uploads = page.get("Uploads", [])
            if not uploads:
                break
            for upload in uploads:
                s3.abort_multipart_upload(
                    Bucket=bucket,
                    Key=upload["Key"],
                    UploadId=upload["UploadId"],
                    ExpectedBucketOwner=account,
                )
    except ClientError as error:
        if _code(error) in ABSENT:
            return deleted
        raise CloudError(
            f"S3 refused while I emptied {bucket} ({_code(error)}). What was deleted stays "
            "deleted. Allow the profile to list and delete object versions and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach S3 while I emptied {bucket} ({type(error).__name__}). What was "
            "deleted stays deleted. Run me again."
        ) from None
    return deleted
