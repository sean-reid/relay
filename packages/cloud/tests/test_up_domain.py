"""`up` with the dashboard on the owner's own host name: the real command, real OpenTofu, and the
stand-in's ACM, CloudFront and Cognito. The stand-in issues a certificate a minute after it is
made, or never while a test keeps certificates pending, as AWS does before the DNS record."""

import dataclasses
import json
import os
from typing import Any

import pytest
from update_support import drift, machine_id

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu

HOST = "relay.example.test"
OTHER = "dashboard.example.test"
READ = ["--profile", "stand-in", "--region", REGION]
ARGS = [*READ, "--email", "owner@example.com", "--month-limit-usd", "5"]
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
FAST = {"RELAY_TEST_CERT_POLL": "2"}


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


def test_a_terminal_is_asked_for_the_host_name_and_an_empty_answer_keeps_cloudfront(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    terminal = Terminal(with_env(sandbox, RELAY_TEST_DASHBOARD_DOMAIN="ask"), ARGS)
    terminal.wait_for("Host name for the dashboard, empty keeps the CloudFront address")
    terminal.send("https://relay.example.test")
    terminal.wait_for("That is not valid")
    terminal.send("")
    terminal.wait_for("Type yes to go ahead")
    assert "Dashboard host name" not in terminal.output
    terminal.send("no")
    assert terminal.finish().code == 1
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_bad_flag_is_refused_in_one_line_before_anything_is_built(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    done = run_without_terminal(sandbox, [*ARGS, "--dashboard-domain", "Relay.example.test"])
    assert done.code == 1
    assert "--dashboard-domain 'Relay.example.test' is not valid" in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_a_host_name_is_served_after_the_certificate_is_issued_and_the_second_apply(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    done = run_with_yes(with_env(sandbox, **FAST), [*ARGS, "--dashboard-domain", HOST])
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes to go ahead")[0]
    assert f"Dashboard host name: {HOST}, with a free certificate for it in us-east-1" in screen
    assert "only after you add two DNS records" in screen
    [cert] = certificates(moto)
    record = cert["DomainValidationOptions"][0]["ResourceRecord"]
    target = distribution(moto)["DomainName"]
    in_order(
        out,
        "Applying the plan.",
        f"Add this DNS record at your DNS host, so AWS can issue the certificate for {HOST}:",
        f"Type   {record['Type']}",
        f"Name   {record['Name']}",
        f"Value  {record['Value']}",
        f"The certificate for {HOST} is issued.",
        f"Applying the plan that serves the dashboard on {HOST}.",
        f"Dashboard: https://{HOST}/",
        f"Add this second DNS record at your DNS host:\n  Type   CNAME\n  Name   {HOST}\n"
        f"  Value  {target}",
    )
    assert aliases(moto) == [HOST]
    assert (
        distribution(moto)["DistributionConfig"]["ViewerCertificate"]["ACMCertificateArn"]
        == (cert["CertificateArn"])
    )
    assert callbacks(moto) == [f"https://{HOST}/"]
    saved = stored(moto)
    assert (saved["dashboard_domain"], saved["dashboard_domain_live"]) == (HOST, True)
    assert variables(sandbox)["dashboard_domain"] == HOST
    assert variables(sandbox)["dashboard_domain_live"] is True
    assert "Nothing to change" not in out
    again = run_with_yes(sandbox, [*ARGS, "--dashboard-domain", HOST])
    assert again.code == 0, clean(again.output)[-3000:]
    assert f"Nothing to change: relay is already set up at https://{HOST}/" in again.output
    assert len(certificates(moto)) == 1

    moto.client("ec2").stop_instances(InstanceIds=[machine_id(moto)])
    drift(moto)
    updated = run_with_yes(sandbox, READ, command="update")
    text = clean(updated.output)
    assert updated.code == 0, text[-4000:]
    assert f"The dashboard is served on your own host name, https://{HOST}/." in text
    assert "aws_cloudfront_distribution" not in text.split("Type yes")[0]
    assert aliases(moto) == [HOST]
    assert callbacks(moto) == [f"https://{HOST}/"]
    assert variables(sandbox)["dashboard_domain_live"] is True

    moto.beats = False
    removed = run_without_terminal(sandbox, [*READ, "--confirm-account", ACCOUNT], command="down")
    gone = clean(removed.output)
    assert removed.code == 0, gone[-4000:]
    assert f"the certificate for {HOST}" in gone
    assert f"The two DNS records you added for {HOST} at your DNS host" in gone
    in_order(
        gone,
        "found nothing left",
        "Remove the two DNS records you added for the dashboard's host name",
    )
    assert certificates(moto) == []


def test_a_wait_that_runs_out_or_is_interrupted_is_picked_up_and_the_rest_follows(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.keep_certificates_pending()
    short = with_env(sandbox, RELAY_TEST_CERT_WAIT="6", **FAST)
    ran_out = run_with_yes(short, [*ARGS, "--dashboard-domain", HOST])
    out = clean(ran_out.output)
    assert ran_out.code == 1, out[-4000:]
    assert f"I don't see the validation record for {HOST} yet" in out
    assert "run me again and I'll pick up where I stopped" in out
    [cert] = certificates(moto)
    assert cert["Status"] == "PENDING_VALIDATION"
    assert aliases(moto) == []
    assert callbacks(moto) == [f"https://{distribution(moto)['DomainName']}/"]
    assert variables(sandbox)["dashboard_domain_live"] is False
    saved = stored(moto)
    assert (saved["dashboard_domain"], saved["dashboard_domain_live"]) == (HOST, False)
    bucket_names = [b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]]
    dashboard = next(n for n in bucket_names if n.startswith("relay-dashboard-"))
    keys = [o["Key"] for o in moto.client("s3").list_objects_v2(Bucket=dashboard)["Contents"]]
    assert "index.html" in keys

    asking = with_env(sandbox, RELAY_TEST_DASHBOARD_DOMAIN="ask", **FAST)
    for flag in ("", OTHER):
        refused = run_with_yes(asking, [*ARGS, "--dashboard-domain", flag])
        assert refused.code == 1, refused.output
        assert "isn't supported yet" in refused.output
    assert len(certificates(moto)) == 1

    status = run_without_terminal(asking, READ, command="status")
    assert f"Waiting for the certificate for {HOST}" in status.output

    waiting = Terminal(asking, ARGS)
    waiting.wait_for("Type yes to go ahead")
    assert "Nothing in the platform changes." in waiting.output
    assert "Host name for the dashboard" not in waiting.output
    waiting.send("yes")
    waiting.wait_for("I check every 15 seconds")
    os.write(waiting.master, b"\x03")
    interrupted = waiting.finish()
    assert interrupted.code == 130, clean(interrupted.output)[-3000:]
    assert "Interrupted. Whatever finished stays finished." in interrupted.output
    assert aliases(moto) == []

    moto.issue_certificates()
    resumed = run_with_yes(asking, ARGS)
    out = clean(resumed.output)
    assert resumed.code == 0, out[-4000:]
    assert "Nothing in the platform changes." in out
    in_order(
        out,
        "Add this DNS record at your DNS host",
        f"The certificate for {HOST} is issued.",
        f"Applying the plan that serves the dashboard on {HOST}.",
        "Add this second DNS record at your DNS host",
    )
    assert len(certificates(moto)) == 1
    assert aliases(moto) == [HOST]
    assert callbacks(moto) == [f"https://{HOST}/"]
    assert stored(moto)["dashboard_domain_live"] is True

    live = run_without_terminal(asking, READ, command="status")
    assert f"Dashboard   https://{HOST}/" in live.output
    assert "Waiting for the certificate" not in live.output
