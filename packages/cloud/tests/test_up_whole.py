"""Is a resource whole after a cut and a finish? Its settings are read back and compared.

OpenTofu saves a resource that was cut short with the values it planned, not the values AWS has.
The command finishes it by planning on a refresh from AWS, so a setting that the follow-up calls
never applied must show up as a change and be applied. This cuts the table, the function, the
user pool and the buckets between their create and the calls that follow it, finishes them, and
compares what the stand-in holds with a clean install's.
"""

import re
import time
from typing import Any

import pytest
from botocore.exceptions import ClientError

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cloud import bucket, states
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    run_with_yes,
    wait_until_only_held_creates_remain,
)

pytestmark = pytest.mark.tofu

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
CUTS = {
    "table, pool and buckets": {
        "dynamodb:UpdateContinuousBackups": "aws_dynamodb_table.",
        "cognito-idp:SetUserPoolMfaConfig": "aws_cognito_user_pool.",
        "s3:ListTagsForResource": "aws_s3_bucket.",
    },
    "function": {"lambda:GetFunction": "aws_lambda_function."},
}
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


@pytest.fixture(scope="module")
def clean(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    from stand_in_world import require_programs

    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("clean") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    first = run_with_yes(sandbox, ARGS)
    assert first.code == 0, first.output[-3000:]
    return settings(stand_in_server)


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


@pytest.mark.parametrize("which", list(CUTS))
def test_what_a_cut_leaves_unapplied_is_applied_when_the_resource_is_finished(
    world: tuple[Moto, Sandbox], clean: dict[str, Any], which: str
) -> None:
    moto, sandbox = world
    held = CUTS[which]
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
    if which.startswith("table"):
        unapplied(moto)
    cut_kinds = {a.split(".")[0] + "." for a in states.tainted_names(platform_state(moto))}
    assert cut_kinds >= set(held.values()), cut_kinds
    time.sleep(1)

    resumed = Terminal(sandbox, ARGS)
    resumed.wait_for("Type yes to go ahead")
    resumed.send("yes")
    done = resumed.finish()
    assert done.code == 0, done.output[-4000:]
    assert states.tainted_names(platform_state(moto)) == []
    assert settings(moto) == clean
