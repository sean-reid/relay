"""A go-live that stops part way: the second apply fails, or it works and the settings write
does not. The next `up` finishes it."""

import pytest
from domain_world import (
    ARGS,
    FAST,
    HOST,
    READ,
    aliases,
    callbacks,
    certificates,
    clean,
    distribution,
    stored,
    up_issuing_at_the_app_step,
    with_env,
)
from update_support import drift, machine_id

from aws_sandbox import Sandbox
from stand_in_world import Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu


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


def test_a_go_live_that_worked_but_could_not_say_so_is_taken_as_live(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    failed = up_issuing_at_the_app_step(
        moto,
        with_env(sandbox, **FAST),
        [*ARGS, "--dashboard-domain", HOST],
        also=Moto.deny_settings_write,
    )
    out = clean(failed.output)
    assert failed.code == 1, out[-4000:]
    assert f"Applying the plan that serves the dashboard on {HOST}." in out
    assert aliases(moto) == [HOST]
    assert callbacks(moto) == [f"https://{HOST}/"]
    assert stored(moto)["dashboard_domain_live"] is False

    asking = with_env(sandbox, RELAY_TEST_DASHBOARD_DOMAIN="ask", **FAST)
    shown = run_without_terminal(asking, READ, command="status")
    assert f"Dashboard   https://{HOST}/" in shown.output
    assert "Waiting for the certificate" not in shown.output

    moto.client("ec2").stop_instances(InstanceIds=[machine_id(moto)])
    drift(moto)
    updated = run_with_yes(asking, READ, command="update")
    text = clean(updated.output)
    assert updated.code == 0, text[-4000:]
    assert f"The dashboard is served on your own host name, https://{HOST}/." in text
    assert "aws_cloudfront_distribution" not in text.split("Type yes")[0]
    assert aliases(moto) == [HOST]
    assert stored(moto)["dashboard_domain_live"] is False

    moto.allow_settings_write()
    finished = run_with_yes(asking, ARGS)
    done = clean(finished.output)
    assert finished.code == 0, done[-4000:]
    assert "Add this DNS record at your DNS host" not in done
    assert "Waiting for ACM" not in done
    target = distribution(moto)["DomainName"]
    assert f"Name   {HOST}\n  Value  {target}" in done
    assert stored(moto)["dashboard_domain_live"] is True
    assert len(certificates(moto)) == 1
