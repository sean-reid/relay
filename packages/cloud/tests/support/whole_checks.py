"""What a cut leaves unapplied, and how to cut a create, finish it, and read the stand-in back."""

import re
import time
from typing import Any

from botocore.exceptions import ClientError

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket, states
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    wait_until_only_held_creates_remain,
)

ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
SUFFIX = re.compile(r"-[0-9a-f]{8}$")


def read(call: Any) -> Any:
    try:
        return call()
    except ClientError as error:
        return f"unreadable: {error.response['Error']['Code']}"


def settings(moto: Moto) -> dict[str, Any]:
    """What the stand-in holds of the settings the follow-up calls of each create apply."""
    ddb, lam, idp, s3 = (moto.client(n) for n in ("dynamodb", "lambda", "cognito-idp", "s3"))
    table = ddb.describe_table(TableName="relay-main")["Table"]
    backups = read(lambda: ddb.describe_continuous_backups(TableName="relay-main"))
    function = lam.get_function_configuration(FunctionName="relay-api")
    versions = [
        v["Version"] for v in lam.list_versions_by_function(FunctionName="relay-api")["Versions"]
    ]
    alias = lam.get_alias(FunctionName="relay-api", Name="live")
    pool_id = idp.list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    pool = idp.describe_user_pool(UserPoolId=pool_id)["UserPool"]
    mfa = read(lambda: idp.get_user_pool_mfa_config(UserPoolId=pool_id))
    clients = idp.list_user_pool_clients(UserPoolId=pool_id, MaxResults=10)["UserPoolClients"]
    found: dict[str, Any] = {
        "table": {
            "protected": table.get("DeletionProtectionEnabled"),
            "billing": table.get("BillingModeSummary", {}).get("BillingMode"),
            "point_in_time": backups
            if isinstance(backups, str)
            else backups["ContinuousBackupsDescription"]
            .get("PointInTimeRecoveryDescription", {})
            .get("PointInTimeRecoveryStatus"),
        },
        "function": {
            "memory": function["MemorySize"],
            "timeout": function["Timeout"],
            "handler": function["Handler"],
            "arch": function["Architectures"],
            "environment": sorted(function.get("Environment", {}).get("Variables", {})),
            "published_versions": sorted(v for v in versions if v != "$LATEST"),
            "live_alias_is_a_published_version": alias["FunctionVersion"] != "$LATEST",
        },
        "pool": {
            "mfa": pool.get("MfaConfiguration"),
            "protected": pool.get("DeletionProtection"),
            "password": pool.get("Policies", {}).get("PasswordPolicy"),
            "software_token": mfa.get("SoftwareTokenMfaConfiguration")
            if isinstance(mfa, dict)
            else mfa,
            "clients": sorted(c["ClientName"] for c in clients),
        },
        "buckets": {},
    }
    for entry in s3.list_buckets()["Buckets"]:
        name = entry["Name"]
        if name.startswith("relay-tfstate"):
            continue
        tagging = read(lambda bucket=name: s3.get_bucket_tagging(Bucket=bucket))
        found["buckets"][SUFFIX.sub("-SUFFIX", name)] = {
            "tags": tagging
            if isinstance(tagging, str)
            else sorted((t["Key"], t["Value"]) for t in tagging["TagSet"]),
            "versioning": s3.get_bucket_versioning(Bucket=name).get("Status"),
        }
    return found


def platform_state(moto: Moto) -> str:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="platform/terraform.tfstate")
    return str(body["Body"].read().decode())


def unapplied(moto: Moto) -> None:
    """What the cut stopped from being applied really is not there yet."""
    ddb, idp = moto.client("dynamodb"), moto.client("cognito-idp")
    backups = ddb.describe_continuous_backups(TableName="relay-main")[
        "ContinuousBackupsDescription"
    ]
    assert backups["PointInTimeRecoveryDescription"]["PointInTimeRecoveryStatus"] != "ENABLED"
    pool = idp.list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    mfa = idp.get_user_pool_mfa_config(UserPoolId=pool)
    assert not mfa.get("SoftwareTokenMfaConfiguration", {}).get("Enabled")


def cut_and_finish(
    world: tuple[Moto, Sandbox],
    held: dict[str, str],
    clean: dict[str, Any],
    *,
    unapplied_first: bool,
) -> None:
    """Cuts the creates of the held calls, finishes them with the next run, and compares what
    the stand-in holds with a clean install's."""
    moto, sandbox = world
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    for action in held:
        if not action.startswith("s3:"):
            moto.hold(action)
    terminal.send("yes")
    terminal.wait_for("Applying the plan.")
    for action in held:
        moto.hold(action)
    for action in held:
        moto.wait_held(action)
    wait_until_only_held_creates_remain(terminal, tuple(held.values()))
    terminal.send("\x03")
    terminal.wait_for("letting it finish first")
    terminal.send("\x03")
    terminal.wait_for("Stopping OpenTofu now")
    cut = terminal.finish()
    for action in held:
        moto.release(action, abandon=True)
    assert cut.code == 130, cut.output[-3000:]
    if unapplied_first:
        unapplied(moto)
    cut_kinds = {a.split(".")[0] + "." for a in states.tainted_names(platform_state(moto))}
    assert cut_kinds >= set(held.values()), cut_kinds
    time.sleep(1)

    resumed = Terminal(sandbox, ARGS)
    resumed.wait_for("Type yes to go ahead")
    resumed.send("yes")
    done = resumed.finish()
    assert done.code == 0, done.output[-4000:]
    assert states.tainted(platform_state(moto)) == []
    assert settings(moto) == clean
