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
    Result,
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


def up_issuing_at_the_app_step(moto: Moto, sandbox: Sandbox, args: list[str]) -> Result:
    """Keeps the certificate pending until `up` has printed the validation record and gone on to
    the GitHub App, as it is before the owner adds the record, then lets ACM issue it."""
    moto.keep_certificates_pending()
    terminal = Terminal(sandbox, args)
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    terminal.wait_for("Skipped the GitHub App")
    moto.issue_certificates()
    return terminal.finish()


def test_a_host_name_is_served_after_the_certificate_is_issued_and_the_second_apply(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    done = up_issuing_at_the_app_step(
        moto, with_env(sandbox, **FAST), [*ARGS, "--dashboard-domain", HOST]
    )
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
        "Skipped the GitHub App",
        f"The certificate for {HOST} is issued.",
        f"Applying the plan that serves the dashboard on {HOST}.",
        f"Dashboard: https://{HOST}/",
        f"It is served there once this DNS record is in place:\n  Type   CNAME\n  Name   {HOST}\n"
        f"  Value  {target}",
        "The worker machine reads the dashboard's address when it starts",
    )
    assert out.count("Dashboard: ") >= 2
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
    assert f"Name   {HOST}" in again.output
    assert f"Value  {target}" in again.output
    assert len(certificates(moto)) == 1

    asking = with_env(sandbox, RELAY_TEST_DASHBOARD_DOMAIN="ask", **FAST)
    for flag in ("", OTHER):
        refused = run_with_yes(asking, [*ARGS, "--dashboard-domain", flag])
        assert refused.code == 1, refused.output
        assert "isn't supported yet" in refused.output
    assert aliases(moto) == [HOST]

    shown = run_without_terminal(asking, READ, command="status")
    assert f"Needs a DNS record: CNAME {HOST} -> {target}" in shown.output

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


def test_a_go_live_apply_that_fails_is_finished_by_the_next_run(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    moto.deny("cognito-idp:UpdateUserPoolClient")
    failed = up_issuing_at_the_app_step(
        moto, with_env(sandbox, **FAST), [*ARGS, "--dashboard-domain", HOST]
    )
    out = clean(failed.output)
    assert failed.code == 1, out[-4000:]
    assert f"Applying the plan that serves the dashboard on {HOST}." in out
    assert "It is served there once this DNS record is in place" not in out
    saved = stored(moto)
    assert (saved["dashboard_domain"], saved["dashboard_domain_live"]) == (HOST, False)
    assert callbacks(moto) != [f"https://{HOST}/"]

    moto.allow("cognito-idp:UpdateUserPoolClient")
    asking = with_env(sandbox, RELAY_TEST_DASHBOARD_DOMAIN="ask", **FAST)
    finished = run_with_yes(asking, ARGS)
    done = clean(finished.output)
    assert finished.code == 0, done[-4000:]
    assert "Add this DNS record at your DNS host" not in done
    target = distribution(moto)["DomainName"]
    assert f"Name   {HOST}\n  Value  {target}" in done
    assert aliases(moto) == [HOST]
    assert callbacks(moto) == [f"https://{HOST}/"]
    assert stored(moto)["dashboard_domain_live"] is True
    assert len(certificates(moto)) == 1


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
    in_order(out, "Add this DNS record at your DNS host", "Skipped the GitHub App", "I don't see")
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
    shown = run_without_terminal(asking, READ, command="status")
    assert f"Waiting for the certificate for {HOST}" in shown.output

    waiting = Terminal(asking, ARGS)
    waiting.wait_for("Type yes to go ahead")
    assert "Nothing in the platform changes." in waiting.output
    assert "Host name for the dashboard" not in waiting.output
    waiting.send("yes")
    waiting.wait_for("checking every 15 seconds")
    os.write(waiting.master, b"\x03")
    interrupted = waiting.finish()
    assert interrupted.code == 130, clean(interrupted.output)[-3000:]
    assert "Interrupted. Whatever finished stays finished." in interrupted.output
    assert aliases(moto) == []

    moto.give_up_on_certificate(cert["CertificateArn"], "VALIDATION_TIMED_OUT")
    replaced = run_with_yes(with_env(asking, RELAY_TEST_CERT_WAIT="6"), ARGS)
    text = clean(replaced.output)
    assert replaced.code == 1, text[-4000:]
    in_order(
        text,
        "Applying the plan.",
        "Add this DNS record at your DNS host",
        "Skipped the GitHub App",
        "I don't see the validation record",
    )
    [fresh] = certificates(moto)
    assert f"Deleted the old certificate {cert['CertificateArn']}" in text
    assert fresh["CertificateArn"] != cert["CertificateArn"]
    assert fresh["Status"] == "PENDING_VALIDATION"
    assert fresh["DomainName"] == HOST
    assert f"Name   {fresh['DomainValidationOptions'][0]['ResourceRecord']['Name']}" in text

    moto.give_up_on_certificate(fresh["CertificateArn"], "EXPIRED")
    expired = run_with_yes(with_env(asking, RELAY_TEST_CERT_WAIT="6"), ARGS)
    text = clean(expired.output)
    assert expired.code == 1, text[-4000:]
    in_order(
        text,
        f"ACM says the certificate for {HOST} is EXPIRED, so I replace it with a new one.",
        "Applying the plan that makes a new certificate.",
        "Add this DNS record at your DNS host",
        "I don't see the validation record",
    )
    [renewed] = certificates(moto)
    assert renewed["CertificateArn"] != fresh["CertificateArn"]
    assert renewed["Status"] == "PENDING_VALIDATION"
    fresh = renewed

    typo = run_with_yes(with_env(asking, RELAY_TEST_CERT_WAIT="6"), [*ARGS, *HOST_FLAG, OTHER])
    changed = clean(typo.output)
    assert typo.code == 1, changed[-4000:]
    screen = changed.split("Type yes to go ahead")[0]
    assert "1 to replace" in screen
    assert "Nothing serves it yet" in screen
    assert f"Dashboard host name: {OTHER}" in screen
    [renamed] = certificates(moto)
    assert renamed["DomainName"] == OTHER
    saved = stored(moto)
    assert (saved["dashboard_domain"], saved["dashboard_domain_live"]) == (OTHER, False)

    dropped = run_with_yes(asking, [*ARGS, *HOST_FLAG, ""])
    removal = clean(dropped.output)
    assert dropped.code == 0, removal[-4000:]
    assert "Dashboard host name" not in removal.split("Type yes to go ahead")[0]
    assert certificates(moto) == []
    assert stored(moto)["dashboard_domain"] == ""

    added = run_with_yes(with_env(asking, RELAY_TEST_CERT_WAIT="6"), [*ARGS, *HOST_FLAG, OTHER])
    assert added.code == 1, clean(added.output)[-3000:]
    [again] = certificates(moto)
    assert again["DomainName"] == OTHER

    moto.issue_certificates()
    resumed = run_with_yes(asking, ARGS)
    out = clean(resumed.output)
    assert resumed.code == 0, out[-4000:]
    assert "Nothing in the platform changes." in out
    in_order(
        out,
        "Add this DNS record at your DNS host",
        f"The certificate for {OTHER} is issued.",
        f"Applying the plan that serves the dashboard on {OTHER}.",
        "It is served there once this DNS record is in place",
    )
    assert len(certificates(moto)) == 1
    assert aliases(moto) == [OTHER]
    assert callbacks(moto) == [f"https://{OTHER}/"]
    assert stored(moto)["dashboard_domain_live"] is True

    live = run_without_terminal(asking, READ, command="status")
    assert f"Dashboard   https://{OTHER}/" in live.output
    assert "Waiting for the certificate" not in live.output
