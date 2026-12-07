"""Whether the dashboard's CloudFront cache is behind its bucket."""

from datetime import datetime, timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

# S3 and CloudFront keep their own clocks, and S3 gives whole seconds.
CLOCK_SLACK = timedelta(seconds=10)


def _newest_upload(s3: Any, bucket: str, account: str) -> datetime | None:
    newest: datetime | None = None
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, ExpectedBucketOwner=account
    ):
        for item in page.get("Contents", []):
            if newest is None or item["LastModified"] > newest:
                newest = item["LastModified"]
    return newest


def _newest_invalidation(cloudfront: Any, distribution: str) -> datetime | None:
    newest: datetime | None = None
    for page in cloudfront.get_paginator("list_invalidations").paginate(
        DistributionId=distribution
    ):
        for item in page.get("InvalidationList", {}).get("Items", []):
            if newest is None or item["CreateTime"] > newest:
                newest = item["CreateTime"]
    return newest


def invalidation_pending(
    cloudfront: Any, s3: Any, bucket: str, distribution: str, account: str
) -> bool:
    """True when an upload is newer than every invalidation, as after an upload that landed
    and an invalidation that then failed."""
    try:
        uploaded = _newest_upload(s3, bucket, account)
        invalidated = _newest_invalidation(cloudfront, distribution)
    except (ClientError, BotoCoreError) as error:
        code = (
            error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else None
        )
        raise CloudError(
            f"I couldn't check whether the dashboard's cache is current ({code or type(error).__name__}). "
            "Run me again."
        ) from None
    if uploaded is None:
        return False
    return invalidated is None or uploaded - invalidated > CLOCK_SLACK
