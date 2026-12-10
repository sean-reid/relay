"""`up` with the dashboard on the owner's own host name: the question, the flag and a first install that goes through both phases, then update, status and down."""

import pytest
from domain_world import (
    ARGS,
    FAST,
    HOST,
    OTHER,
    READ,
    aliases,
    callbacks,
    certificates,
    clean,
    distribution,
    in_order,
    stored,
    up_issuing_at_the_app_step,
    variables,
    with_env,
)
from update_support import drift, machine_id

from aws_sandbox import Sandbox
from stand_in_world import ACCOUNT, Moto, Terminal, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu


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
