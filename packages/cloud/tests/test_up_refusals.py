"""Everything the command refuses, and that a refusal leaves the account as it was."""

import json

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, Terminal, objects, run_with_yes, run_without_terminal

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


def untouched(moto: Moto) -> None:
    assert moto.client("s3").list_buckets()["Buckets"] == []
    assert moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"] == []
    assert moto.client("dynamodb").list_tables()["TableNames"] == []


def test_without_a_terminal_it_shows_the_plan_and_stops_before_any_change(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    done = run_without_terminal(sandbox, ARGS)
    assert done.code == 1
    assert "no terminal to type yes in" in done.output
    assert "Nothing has been changed in AWS so far" in done.output
    assert "0 to delete" in done.output
    assert "AWS creates its own managed key" in done.output
    assert "apart from the free managed key" in done.output
    assert "API package: upload it (" in done.output
    assert "Settings: store your answers" in done.output
    assert "Settings file: write" in done.output
    assert "cost not known" not in done.output.lower()
    assert "Traceback" not in done.output
    untouched(moto)


def test_an_answer_other_than_yes_changes_nothing(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    for answer in ("y", "YES", "no", ""):
        done = run_with_yes(sandbox, ARGS, answer=answer)
        assert done.code == 1, done.output[-2000:]
        assert "you didn't type yes" in done.output.lower()
        untouched(moto)


def test_the_account_is_checked_again_after_the_screen(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    terminal = Terminal(sandbox, ARGS)
    terminal.wait_for("Type yes to go ahead")
    sts = moto.client("sts")
    other = sts.assume_role(
        RoleArn="arn:aws:iam::210987654321:role/elsewhere", RoleSessionName="swap"
    )["Credentials"]
    sandbox.use_keys(other["AccessKeyId"], other["SecretAccessKey"], other["SessionToken"])
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 1
    assert "now answers as account 210987654321" in done.output
    assert "you read account 123456789012" in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_deployment_made_by_hand_is_refused_with_nothing_changed(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.client("dynamodb").create_table(
        TableName="relay-main",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
    )
    moto.client("ssm").put_parameter(Name="/relay/config/month_limit_usd", Value="5", Type="String")
    before = objects(moto)
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 1
    assert "didn't make" in done.output
    assert "/relay/config/month_limit_usd" in done.output
    assert "the table relay-main" in done.output
    assert "I changed nothing" in done.output
    assert objects(moto) == before == {}
    assert moto.client("dynamodb").list_tables()["TableNames"] == ["relay-main"]
    assert moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"] == []
    assert not (sandbox.home / ".relay" / "env").exists()


def test_a_function_alone_is_refused_too(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    role = moto.client("iam").create_role(RoleName="r", AssumeRolePolicyDocument="{}")["Role"]
    moto.client("lambda").create_function(
        FunctionName="relay-api",
        Runtime="python3.13",
        Role=role["Arn"],
        Handler="h.h",
        Code={"ZipFile": b"PK\x05\x06" + b"\0" * 18},
    )
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 1
    assert "the function relay-api" in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


@pytest.mark.parametrize("missing", ["versioning", "public block", "encryption"])
def test_a_state_bucket_that_is_not_safe_is_refused(
    world: tuple[Moto, Sandbox], missing: str
) -> None:
    moto, sandbox = world
    s3 = moto.client("s3")
    s3.create_bucket(Bucket=STATE_BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
    if missing != "versioning":
        s3.put_bucket_versioning(Bucket=STATE_BUCKET, VersioningConfiguration={"Status": "Enabled"})
    if missing != "public block":
        s3.put_public_access_block(
            Bucket=STATE_BUCKET,
            PublicAccessBlockConfiguration=dict.fromkeys(bucket.PUBLIC_BLOCK, True),
        )
    if missing != "encryption":
        s3.put_bucket_encryption(
            Bucket=STATE_BUCKET,
            ServerSideEncryptionConfiguration={
                "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
            },
        )
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 1
    assert "I won't keep state in it" in done.output
    expected = {
        "versioning": "versioning is not enabled",
        "public block": "public access block is not set",
        "encryption": "default encryption is not set",
    }[missing]
    assert expected in done.output
    assert s3.list_objects_v2(Bucket=STATE_BUCKET).get("Contents") is None


def test_a_state_bucket_with_one_public_setting_off_is_refused(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    s3 = moto.client("s3")
    s3.create_bucket(Bucket=STATE_BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
    s3.put_bucket_versioning(Bucket=STATE_BUCKET, VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_encryption(
        Bucket=STATE_BUCKET,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    block = dict.fromkeys(bucket.PUBLIC_BLOCK, True) | {"BlockPublicPolicy": False}
    s3.put_public_access_block(Bucket=STATE_BUCKET, PublicAccessBlockConfiguration=block)
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 1
    assert "leaves BlockPublicPolicy off" in done.output


def test_an_sso_role_with_a_path_is_passed_on_with_its_path(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    iam = moto.client("iam")
    path = "/aws-reserved/sso.amazonaws.com/"
    role = iam.create_role(
        RoleName="AWSReservedSSO_Admin_0123456789abcdef", Path=path, AssumeRolePolicyDocument="{}"
    )["Role"]
    assert role["Arn"].endswith(f"role{path}AWSReservedSSO_Admin_0123456789abcdef")
    creds = moto.client("sts").assume_role(RoleArn=role["Arn"], RoleSessionName="me@example.com")[
        "Credentials"
    ]
    sandbox.use_keys(creds["AccessKeyId"], creds["SecretAccessKey"], creds["SessionToken"])
    done = run_without_terminal(sandbox, ARGS)
    assert "no terminal to type yes in" in done.output, done.output[-2000:]
    variables = json.loads(
        (
            sandbox.home / ".relay/cloud" / f"{ACCOUNT}-{REGION}-relay" / "preview.tfvars.json"
        ).read_text()
    )
    assert variables["controller_principal_arn"] == role["Arn"]
    assert "/aws-reserved/sso.amazonaws.com/" in variables["controller_principal_arn"]


def test_a_user_pool_with_the_name_and_no_deployment_is_refused_as_a_name_in_use(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.client("cognito-idp").create_user_pool(PoolName="relay-owner")
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 1, done.output[-3000:]
    assert "uses the names one would use: the user pool relay-owner" in done.output
    assert "Type yes" not in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []
