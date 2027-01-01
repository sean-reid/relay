"""Putting a changed API environment live: every place a run can be cut between the apply and the
wait, the health check and its rollback against a server, and the refusal to publish code that was
rejected. The month limit is the setting that changes.

One run applies a new limit and stops before putting it live. Each test starts from that point, as
it was left, because the apply is the same for every place a later run can be cut."""

import dataclasses
import io
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from health_stand_in import Health
from stand_in_state import Standard, restore, snapshot

from aws_sandbox import REGION, Sandbox
from stand_in_world import Moto, Terminal, run_with_yes

pytestmark = pytest.mark.tofu

APPLIED = "applied"
OLD, NEW = 5, 6


def args(limit: int) -> list[str]:
    return [
        "--profile",
        "stand-in",
        "--region",
        REGION,
        "--email",
        "owner@example.com",
        "--month-limit-usd",
        str(limit),
    ]


@dataclasses.dataclass
class Applied:
    moto: Moto
    sandbox: Sandbox
    health: Health
    keep: Path
    screen: str


def live(moto: Moto) -> str:
    config = moto.client("lambda").get_function_configuration(
        FunctionName="relay-api", Qualifier="live"
    )
    return str(config["Environment"]["Variables"]["RELAY_MONTH_LIMIT_USD"])


@pytest.fixture(scope="module")
def applied_once(standard: Standard, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Applied]:
    standard.restore()
    health = Health()
    env = {**standard.sandbox.env, "RELAY_TEST_HEALTH": health.url}
    sandbox = dataclasses.replace(standard.sandbox, env=env)
    assert live(standard.moto) == str(OLD)
    terminal = Terminal(sandbox, args(NEW), stop_after="apply")
    terminal.wait_for("Type yes to go ahead")
    screen = terminal.output
    assert live(standard.moto) == str(OLD)
    terminal.send("yes")
    cut = terminal.finish()
    assert cut.code == 3, cut.output[-3000:]
    assert live(standard.moto) == str(OLD)
    keep = tmp_path_factory.mktemp("applied") / "home"
    snapshot(standard.moto, sandbox.home, APPLIED, keep)
    yield Applied(standard.moto, sandbox, health, keep, screen)
    health.stop()


@pytest.fixture
def applied(applied_once: Applied) -> Applied:
    restore(applied_once.moto, applied_once.sandbox.home, APPLIED, applied_once.keep)
    applied_once.health.status = 200
    return applied_once


def test_a_new_limit_is_shown_with_what_it_changes_before_the_yes(applied: Applied) -> None:
    assert "aws_lambda_function.api (environment)" in applied.screen, applied.screen
    assert "publish its function again and move the live alias" in applied.screen
    assert f"The API reports ${NEW}; the worker keeps the limit" in applied.screen


def test_a_new_limit_goes_live_in_one_uninterrupted_run(standard: Standard) -> None:
    standard.restore()
    health = Health()
    try:
        env = {**standard.sandbox.env, "RELAY_TEST_HEALTH": health.url}
        sandbox = dataclasses.replace(standard.sandbox, env=env)
        assert live(standard.moto) == str(OLD)
        done = run_with_yes(sandbox, args(NEW))
        assert done.code == 0, done.output[-3000:]
        assert "Putting the API's new settings live." in done.output
        assert "HTTP 200, version test" in done.output
        assert health.asked > 0
        assert live(standard.moto) == str(NEW)
    finally:
        health.stop()


def test_a_cut_after_the_apply_is_finished_by_the_next_run(applied: Applied) -> None:
    assert live(applied.moto) == str(OLD)
    asked = applied.health.asked
    done = run_with_yes(applied.sandbox, args(NEW))
    assert done.code == 0, done.output[-3000:]
    assert "Putting the API's new settings live." in done.output
    assert "now serves version" in done.output
    assert "HTTP 200, version test" in done.output
    assert applied.health.asked > asked
    assert live(applied.moto) == str(NEW)


def test_a_run_killed_between_the_publish_and_the_alias_move_is_finished_by_the_next(
    applied: Applied,
) -> None:
    moto = applied.moto
    moto.hold("lambda:UpdateAlias")
    terminal = Terminal(applied.sandbox, args(NEW))
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    moto.wait_held("lambda:UpdateAlias")
    terminal.process.kill()
    terminal.finish()
    moto.release("lambda:UpdateAlias", abandon=True)
    assert live(moto) == str(OLD)
    done = run_with_yes(applied.sandbox, args(NEW))
    assert done.code == 0, done.output[-3000:]
    assert "Putting the API's new settings live." in done.output
    assert live(moto) == str(NEW)


def test_a_cut_after_the_alias_moved_leaves_nothing_to_publish(applied: Applied) -> None:
    cut = run_with_yes(applied.sandbox, args(NEW), stop_after="published")
    assert cut.code == 3, cut.output[-3000:]
    assert live(applied.moto) == str(NEW)
    done = run_with_yes(applied.sandbox, args(NEW))
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output
    assert "Putting the API's new settings live." not in done.output


def test_a_failed_health_check_moves_the_alias_back_and_the_machine_is_still_reported(
    applied: Applied,
) -> None:
    applied.health.status = 500
    failed = run_with_yes(applied.sandbox, args(NEW))
    assert failed.code == 1, failed.output[-3000:]
    assert "was rejected (HTTP 500)" in failed.output
    assert "the live API still serves the old ones" in failed.output
    assert "Worker: it last beat at" in failed.output
    assert live(applied.moto) == str(OLD)
    applied.health.status = 200
    done = run_with_yes(applied.sandbox, args(NEW))
    assert done.code == 0, done.output[-3000:]
    assert live(applied.moto) == str(NEW)


def test_rejected_code_is_not_published_with_new_settings_until_update_replaces_it(
    applied: Applied,
) -> None:
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("relay_api/handler.py", "def handler(event, context): ...\n")
    applied.moto.client("lambda").update_function_code(
        FunctionName="relay-api", ZipFile=other.getvalue()
    )
    refused = run_with_yes(applied.sandbox, args(NEW))
    assert refused.code == 1, refused.output[-3000:]
    assert "is not the code its live alias serves" in refused.output
    assert "relay cloud update`, and then run me again" in " ".join(refused.output.split())
    assert "Type yes" not in refused.output
    assert live(applied.moto) == str(OLD)
    lam = applied.moto.client("lambda")

    def version() -> str:
        return str(lam.get_alias(FunctionName="relay-api", Name="live")["FunctionVersion"])

    before = version()
    ec2 = applied.moto.client("ec2")
    machine = ec2.describe_instances()["Reservations"][0]["Instances"][0]["InstanceId"]
    # `update` waits for an awake worker to stop itself, which nothing in the stand-in does.
    ec2.stop_instances(InstanceIds=[machine])
    repaired = run_with_yes(applied.sandbox, args(NEW)[:4], command="update")
    assert repaired.code == 0, repaired.output[-3000:]
    assert "to replace the code its last deploy left behind" in " ".join(repaired.output.split())
    assert version() != before
    latest = lam.get_function_configuration(FunctionName="relay-api")["CodeSha256"]
    served = lam.get_function_configuration(FunctionName="relay-api", Qualifier="live")
    assert served["CodeSha256"] == latest
    again = run_with_yes(applied.sandbox, args(NEW))
    assert again.code == 0, again.output[-3000:]
    assert live(applied.moto) == str(NEW)
