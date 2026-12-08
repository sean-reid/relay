"""The stand-in and a home directory go back to exactly what was saved, and nothing else moves."""

import io
import zipfile
from pathlib import Path

import pytest
from stand_in_state import restore, snapshot

from stand_in_world import Moto, objects

CONFIG = {
    "Name": "kept",
    "SecurityHeadersConfig": {"ContentTypeOptions": {"Override": True}},
}


def make_function(moto: Moto, name: str) -> None:
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as archive:
        archive.writestr("h.py", "def h(event, context): return 1\n")
    role = moto.client("iam").create_role(RoleName=f"{name}-role", AssumeRolePolicyDocument="{}")
    moto.client("lambda").create_function(
        FunctionName=name,
        Runtime="python3.12",
        Role=role["Role"]["Arn"],
        Handler="h.h",
        Code={"ZipFile": code.getvalue()},
        Publish=True,
    )


def what_is_there(moto: Moto) -> dict[str, object]:
    ssm, lam = moto.client("ssm"), moto.client("lambda")
    pool = moto.client("cognito-idp")
    return {
        "objects": objects(moto),
        "parameters": sorted(p["Name"] for p in ssm.describe_parameters()["Parameters"]),
        "functions": sorted(f["FunctionName"] for f in lam.list_functions()["Functions"]),
        "versions": sorted(
            v["Version"]
            for f in lam.list_functions()["Functions"]
            for v in lam.list_versions_by_function(FunctionName=f["FunctionName"])["Versions"]
        ),
        "pools": sorted(p["Name"] for p in pool.list_user_pools(MaxResults=10)["UserPools"]),
        "tables": moto.client("dynamodb").list_tables()["TableNames"],
    }


@pytest.fixture
def world(stand_in_server: Moto, tmp_path: Path) -> tuple[Moto, Path, Path]:
    stand_in_server.reset()
    home = tmp_path / "home"
    (home / ".relay").mkdir(parents=True)
    (home / ".relay" / "env").write_text("kept\n")
    return stand_in_server, home, tmp_path / "kept"


def test_a_restore_puts_back_what_a_save_held_including_every_version_of_an_object(
    world: tuple[Moto, Path, Path],
) -> None:
    moto, home, keep = world
    s3 = moto.client("s3")
    s3.create_bucket(
        Bucket="versioned", CreateBucketConfiguration={"LocationConstraint": "us-west-2"}
    )
    s3.put_bucket_versioning(Bucket="versioned", VersioningConfiguration={"Status": "Enabled"})
    for body in (b"one", b"two", b"three"):
        s3.put_object(Bucket="versioned", Key="state", Body=body)
    make_function(moto, "kept-function")
    moto.client("ssm").put_parameter(Name="/kept", Value="1", Type="String")
    moto.client("cognito-idp").create_user_pool(PoolName="kept")
    moto.client("dynamodb").create_table(
        TableName="kept",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
    )
    cloudfront = moto.client("cloudfront")
    made = cloudfront.create_response_headers_policy(ResponseHeadersPolicyConfig=CONFIG)
    policy = made["ResponseHeadersPolicy"]["Id"]
    saved = what_is_there(moto)
    assert len(s3.list_object_versions(Bucket="versioned")["Versions"]) == 3
    snapshot(moto, home, "test", keep)

    s3.put_object(Bucket="versioned", Key="state", Body=b"four")
    s3.put_object(Bucket="versioned", Key="other", Body=b"x")
    make_function(moto, "added-function")
    moto.client("lambda").delete_function(FunctionName="kept-function")
    moto.client("ssm").put_parameter(Name="/added", Value="1", Type="String")
    moto.client("dynamodb").delete_table(TableName="kept")
    cloudfront.delete_response_headers_policy(Id=policy)
    (home / ".relay" / "env").write_text("changed\n")
    assert what_is_there(moto) != saved

    restore(moto, home, "test", keep)
    assert what_is_there(moto) == saved
    assert (home / ".relay" / "env").read_text() == "kept\n"
    assert (
        cloudfront.get_response_headers_policy(Id=policy)["ResponseHeadersPolicy"]["Id"] == policy
    )
    assert s3.get_object(Bucket="versioned", Key="state")["Body"].read() == b"three"
    assert len(s3.list_object_versions(Bucket="versioned")["Versions"]) == 3


def test_a_save_can_be_restored_again_and_again(world: tuple[Moto, Path, Path]) -> None:
    moto, home, keep = world
    moto.client("ssm").put_parameter(Name="/kept", Value="1", Type="String")
    snapshot(moto, home, "again", keep)
    for turn in range(3):
        moto.client("ssm").put_parameter(Name=f"/turn-{turn}", Value="1", Type="String")
        restore(moto, home, "again", keep)
        names = [p["Name"] for p in moto.client("ssm").describe_parameters()["Parameters"]]
        assert names == ["/kept"]


def test_a_hold_left_by_one_test_does_not_reach_the_next(world: tuple[Moto, Path, Path]) -> None:
    moto, home, keep = world
    snapshot(moto, home, "holds", keep)
    moto.hold("sns:CreateTopic")
    moto.set_quota(default=1)
    restore(moto, home, "holds", keep)
    assert not list(moto.control.glob("hold-*"))
    assert not (moto.control / "quota").exists()
