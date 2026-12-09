"""A record of the shape `module` writes, for the tests that print or read one."""

from relay_cloud.module_record import Record

SHA = "0123456789abcdef0123456789abcdef01234567"
BUCKET = "relay-tfstate-abc"


def record(email: str = "owner@example.com") -> Record:
    return Record(
        account="123456789012",
        region="us-west-2",
        name_prefix="relay",
        owner_email=email,
        month_limit_usd="5",
        controller_principal_arn="arn:aws:iam::123456789012:user/owner",
        state_bucket=BUCKET,
        release=SHA,
        zone="us-west-2a",
        instance_type="t4g.large",
        data_volume_gb=64,
        budget_usd=20,
        lifecycle_schedule_enabled=True,
        api_artifact={"s3_bucket": BUCKET, "s3_key": "artifacts/a.zip", "s3_object_version": "v1"},
        broker_artifact={
            "s3_bucket": BUCKET,
            "s3_key": "artifacts/b.zip",
            "s3_object_version": "v2",
        },
    )
