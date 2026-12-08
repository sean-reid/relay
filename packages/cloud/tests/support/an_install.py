"""An install made by the real `up` in the stand-in, for the tests of what reads or removes one."""

import dataclasses
import json
import shutil
import time
from pathlib import Path
from typing import Any

from api_stand_in import BEARER

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cli.auth import Tokens
from relay_cli.tokenstore import FileStore
from relay_cloud import bucket, settings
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

    def state(self) -> dict[str, Any]:
        body = self.moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=settings.STATE_KEY)
        return dict(json.loads(body["Body"].read()))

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
