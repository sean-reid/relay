"""A host name that is not live yet: a wait that runs out, a Ctrl-C, a certificate ACM
gave up on, a changed name, a removed one and a name added again."""

import os

import pytest
from domain_world import (
    ARGS,
    FAST,
    HOST,
    HOST_FLAG,
    OTHER,
    READ,
    aliases,
    callbacks,
    certificates,
    clean,
    distribution,
    in_order,
    stored,
    variables,
    with_env,
)

from aws_sandbox import Sandbox
from stand_in_world import Moto, Terminal, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu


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
    in_order(
        out,
        " uploaded, ",
        "Add this DNS record at your DNS host",
        "Skipped the GitHub App",
        "I don't see",
    )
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

    moto.give_up_on_certificate(renamed["CertificateArn"], "VALIDATION_TIMED_OUT")
    dropped = run_with_yes(asking, [*ARGS, *HOST_FLAG, ""])
    removal = clean(dropped.output)
    assert dropped.code == 0, removal[-4000:]
    assert f"Deleted the old certificate {renamed['CertificateArn']}" in removal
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
