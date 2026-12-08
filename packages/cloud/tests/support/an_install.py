"""An install made by the real `up` in the stand-in, for the tests of what reads or removes one."""

import contextlib
import dataclasses
import json
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from api_stand_in import BEARER
from botocore.exceptions import ClientError

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cli.auth import Tokens
from relay_cli.tokenstore import FileStore
from relay_cloud import bucket, removal, settings
from relay_cloud.inventory import Inventory, parse
from stand_in_world import ACCOUNT, Moto, Result, require_programs, run_with_yes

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
READ_ARGS = ["--profile", "stand-in", "--region", REGION]
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
APP_PARAMETERS = ("/relay/secrets/github-app-id", "/relay/secrets/github-app-key")
APP_SECRET = "app-secret-value-0123456789abcdef"


@dataclasses.dataclass
class Installed:
    moto: Moto
    sandbox: Sandbox
    first: Result
    profile_two: str | None = None

    def state(self) -> dict[str, Any]:
        body = self.moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=settings.STATE_KEY)
        return dict(json.loads(body["Body"].read()))

    def inventory(self) -> Inventory:
        body = self.moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=settings.STATE_KEY)
        return parse(body["Body"].read().decode())

    def put_state(self, text: str) -> None:
        self.moto.client("s3").put_object(Bucket=STATE_BUCKET, Key=settings.STATE_KEY, Body=text)

    def output(self, name: str) -> Any:
        return self.state()["outputs"][name]["value"]

    def sign_in(
        self, *, lifetime: float = 3600, refresh: bool = False, client: str | None = None
    ) -> None:
        """Stores a login for this install's CLI client where the CLI keeps it."""
        client = client or next(
            line.split("=", 1)[1]
            for line in self.output("cli_env").splitlines()
            if line.startswith("RELAY_CLI_CLIENT_ID=")
        )
        tokens = Tokens(
            access_token=BEARER,
            refresh_token="refresh" if refresh else None,
            expires_at=time.time() + lifetime,
            email="owner@example.com",
            sub="owner",
        )
        FileStore(self.sandbox.home / ".relay" / "auth").set(client, tokens.dump())

    @contextmanager
    def altered(self, key: str, change: str, to: str, *, once: bool = False) -> Iterator[None]:
        """An object in the state bucket with `change` replaced by `to`, everywhere or with `once`
        in the first place only, put back afterwards."""
        s3 = self.moto.client("s3")
        original = s3.get_object(Bucket=STATE_BUCKET, Key=key)["Body"].read().decode()
        assert change in original, f"{change!r} is not in {key}"
        s3.put_object(
            Bucket=STATE_BUCKET, Key=key, Body=original.replace(change, to, 1 if once else -1)
        )
        try:
            yield
        finally:
            s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=original)

    @contextmanager
    def in_account(self, account: str) -> Iterator[str]:
        """The profile answers as a role in another account, with the role made there. It
        yields the access key the other account's calls carry in the stand-in's log."""
        keys = self.moto.client("sts").assume_role(
            RoleArn=f"arn:aws:iam::{account}:role/elsewhere", RoleSessionName="swap"
        )["Credentials"]
        elsewhere = self.moto.client(
            "iam",
            key=keys["AccessKeyId"],
            secret=keys["SecretAccessKey"],
            aws_session_token=keys["SessionToken"],
        )
        with contextlib.suppress(ClientError):
            elsewhere.create_role(RoleName="elsewhere", AssumeRolePolicyDocument="{}")
        owner = self.sandbox.credentials.read_text()
        self.sandbox.use_keys(keys["AccessKeyId"], keys["SecretAccessKey"], keys["SessionToken"])
        try:
            yield str(keys["AccessKeyId"])
        finally:
            self.sandbox.credentials.write_text(owner)

    def make_state_bucket(self, prefix: str, region: str = REGION) -> str:
        """A bucket with the derived name for the prefix, as safe as `up` makes one: versioned,
        encrypted and private. `region` may be one the name was not derived for."""
        s3 = self.moto.client("s3", region_name=region)
        name = bucket.name_for(ACCOUNT, REGION, prefix)
        if region == "us-east-1":
            s3.create_bucket(Bucket=name)
        else:
            s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": region})
        s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
        s3.put_bucket_encryption(
            Bucket=name,
            ServerSideEncryptionConfiguration={
                "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
            },
        )
        s3.put_public_access_block(
            Bucket=name, PublicAccessBlockConfiguration=dict.fromkeys(bucket.PUBLIC_BLOCK, True)
        )
        return name

    def table_protected(self) -> bool | None:
        name = self.inventory().attribute("aws_dynamodb_table", "main", "name")
        try:
            found = self.moto.client("dynamodb").describe_table(TableName=name)["Table"]
        except ClientError:
            return None
        return bool(found["DeletionProtectionEnabled"])

    def pool_protection(self) -> str | None:
        pool = self.inventory().one("aws_cognito_user_pool", "main")
        assert pool is not None
        try:
            found = self.moto.client("cognito-idp").describe_user_pool(UserPoolId=pool.id)
        except ClientError:
            return None
        return str(found["UserPool"].get("DeletionProtection"))

    def rule_state(self) -> str | None:
        rule = self.inventory().one("aws_cloudwatch_event_rule", "lifecycle")
        assert rule is not None
        try:
            found = self.moto.client("events").describe_rule(Name=rule.attributes["name"])
        except ClientError:
            return None
        return str(found["State"])

    def machine_state(self) -> str | None:
        machine = self.inventory().one("aws_instance", "worker")
        assert machine is not None
        try:
            found = self.moto.client("ec2").describe_instances(InstanceIds=[machine.id])
        except ClientError:
            return None
        return str(found["Reservations"][0]["Instances"][0]["State"]["Name"])

    def marker(self) -> removal.Marker | None:
        return removal.read(self.moto.client("s3"), STATE_BUCKET, ACCOUNT)

    def second_profile(self) -> tuple[list[str], str]:
        """A second user of the same account, as a profile of its own, so that a second command
        can run beside the first and be told apart in the stand-in's log. The profile's flags,
        and its access key. Made once."""
        if self.profile_two is None:
            iam = self.moto.client("iam")
            iam.create_user(UserName="owner-two")
            key = iam.create_access_key(UserName="owner-two")["AccessKey"]
            with self.sandbox.credentials.open("a") as handle:
                handle.write(
                    f"\n[stand-in-two]\naws_access_key_id = {key['AccessKeyId']}\n"
                    f"aws_secret_access_key = {key['SecretAccessKey']}\n"
                )
            with Path(self.sandbox.env["AWS_CONFIG_FILE"]).open("a") as handle:
                handle.write(f"\n[profile stand-in-two]\nregion = {REGION}\n")
            self.profile_two = str(key["AccessKeyId"])
        return ["--profile", "stand-in-two", "--region", REGION], self.profile_two

    def marker_versions(self) -> int:
        found = self.moto.client("s3").list_object_versions(
            Bucket=STATE_BUCKET, Prefix=settings.REMOVING_KEY
        )
        return len(found.get("Versions", []))

    def drop_marker(self) -> None:
        """Takes every version of the removal marker out of the state bucket."""
        s3 = self.moto.client("s3")
        found = s3.list_object_versions(Bucket=STATE_BUCKET, Prefix=settings.REMOVING_KEY)
        for item in (*found.get("Versions", []), *found.get("DeleteMarkers", [])):
            s3.delete_object(Bucket=STATE_BUCKET, Key=item["Key"], VersionId=item["VersionId"])

    def intact(self) -> None:
        """Nothing of the install has been touched: no marker, the schedule on, the worker up,
        both protections on."""
        assert self.marker_versions() == 0
        assert (self.rule_state(), self.machine_state()) == ("ENABLED", "running")
        assert (self.table_protected(), self.pool_protection()) == (True, "ACTIVE")

    def sign_out(self) -> None:
        shutil.rmtree(self.sandbox.home / ".relay" / "auth", ignore_errors=True)

    def with_env(self, **extra: str) -> Sandbox:
        return dataclasses.replace(self.sandbox, env={**self.sandbox.env, **extra})

    def store_app(self) -> None:
        ssm = self.moto.client("ssm")
        for name in APP_PARAMETERS:
            ssm.put_parameter(Name=name, Value=APP_SECRET, Type="SecureString", Overwrite=True)

    def allow_repositories(self, names: str) -> None:
        self.moto.client("ssm").put_parameter(
            Name="/relay/config/broker_repositories", Value=names, Type="String", Overwrite=True
        )


def install(moto: Moto, parent: Path, github: str | None = None) -> Installed:
    """Resets the stand-in, makes the owner's profile in it and runs `up` to the end."""
    require_programs()
    moto.reset()
    iam = moto.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(parent / "home", moto.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    sandbox.env["RELAY_TEST_BEAT_POLL"] = "1"
    if github:
        sandbox.env["RELAY_TEST_GITHUB"] = github
    first = run_with_yes(sandbox, ARGS)
    assert first.code == 0, first.output[-3000:]
    moto.beats = False
    return Installed(moto, sandbox, first)
