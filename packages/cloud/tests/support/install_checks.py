"""What an install that has run to the end leaves behind."""

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, emails

STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")


def finished(moto: Moto, sandbox: Sandbox) -> None:
    s3 = moto.client("s3")
    names = [b["Name"] for b in s3.list_buckets()["Buckets"]]
    dashboard = next(n for n in names if n.startswith("relay-dashboard-"))
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=dashboard)["Contents"]]
    assert {"index.html", "config.json", "sw.js"} <= set(keys)
    pool = moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    users = moto.client("cognito-idp").list_users(UserPoolId=pool)["Users"]
    assert emails(users) == ["owner@example.com"]
    assert (sandbox.home / ".relay" / "env").is_file()
    settings = s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")
    assert b"owner@example.com" in settings["Body"].read()
