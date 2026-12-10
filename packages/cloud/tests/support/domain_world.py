"""What the end-to-end tests of a dashboard host name share."""

import dataclasses
import json
from collections.abc import Callable
from typing import Any

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, Result, Terminal

HOST = "relay.example.test"
OTHER = "dashboard.example.test"
READ = ["--profile", "stand-in", "--region", REGION]
ARGS = [*READ, "--email", "owner@example.com", "--month-limit-usd", "5"]
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
FAST = {"RELAY_TEST_CERT_POLL": "2"}
HOST_FLAG = ["--dashboard-domain"]


def with_env(sandbox: Sandbox, **env: str) -> Sandbox:
    return dataclasses.replace(sandbox, env={**sandbox.env, **env})


def certificates(moto: Moto) -> list[dict[str, Any]]:
    acm = moto.client("acm", region_name="us-east-1")
    return [
        acm.describe_certificate(CertificateArn=c["CertificateArn"])["Certificate"]
        for c in acm.list_certificates()["CertificateSummaryList"]
    ]


def distribution(moto: Moto) -> dict[str, Any]:
    cloudfront = moto.client("cloudfront")
    found = cloudfront.list_distributions()["DistributionList"]["Items"][0]
    return dict(cloudfront.get_distribution(Id=found["Id"])["Distribution"])


def aliases(moto: Moto) -> list[str]:
    return list(distribution(moto)["DistributionConfig"]["Aliases"].get("Items", []))


def callbacks(moto: Moto) -> list[str]:
    cognito = moto.client("cognito-idp")
    pool = cognito.list_user_pools(MaxResults=10)["UserPools"][0]["Id"]
    found: list[str] = []
    for client in cognito.list_user_pool_clients(UserPoolId=pool, MaxResults=10)["UserPoolClients"]:
        described = cognito.describe_user_pool_client(UserPoolId=pool, ClientId=client["ClientId"])
        found += described["UserPoolClient"].get("CallbackURLs", [])
    return sorted({url for url in found if url.startswith("https://")})


def stored(moto: Moto) -> dict[str, Any]:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"]
    return dict(json.loads(body.read()))


def variables(sandbox: Sandbox) -> dict[str, Any]:
    folder = sandbox.home / ".relay" / "cloud" / f"{ACCOUNT}-{REGION}-relay"
    return dict(json.loads((folder / "platform.tfvars.json").read_text()))


def clean(output: str) -> str:
    return output.replace("\r", "")


def in_order(output: str, *parts: str) -> None:
    places = [output.index(part) for part in parts]
    assert places == sorted(places), list(zip(parts, places, strict=True))


def up_issuing_at_the_app_step(
    moto: Moto, sandbox: Sandbox, args: list[str], also: Callable[[Moto], None] | None = None
) -> Result:
    """Keeps the certificate pending until `up` has printed the validation record and gone on to
    the GitHub App, as it is before the owner adds the record, then lets ACM issue it and runs
    `also`, so a test can break what comes next."""
    moto.keep_certificates_pending()
    terminal = Terminal(sandbox, args)
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    terminal.wait_for("Skipped the GitHub App")
    moto.issue_certificates()
    if also is not None:
        also(moto)
    return terminal.finish()
