"""Putting a changed API environment live: every place a run can be cut between the apply and the
wait, the health check and its rollback against a server, and the refusal to publish code that was
rejected. The month limit is the setting that changes."""

import dataclasses
import io
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from health_stand_in import Health

from aws_sandbox import REGION, Sandbox, make_sandbox
from stand_in_world import Moto, Result, Terminal, require_programs, run_with_yes

pytestmark = pytest.mark.tofu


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
class Deployed:
    moto: Moto
    sandbox: Sandbox
    health: Health
    first: Result


@pytest.fixture(scope="module")
def deployed(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Deployed]:
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("republish") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    health = Health()
    sandbox.env["RELAY_TEST_HEALTH"] = health.url
    yield Deployed(stand_in_server, sandbox, health, run_with_yes(sandbox, args(5)))
    health.stop()


def live(moto: Moto) -> str:
    config = moto.client("lambda").get_function_configuration(
        FunctionName="relay-api", Qualifier="live"
    )
    return str(config["Environment"]["Variables"]["RELAY_MONTH_LIMIT_USD"])


def test_a_fresh_install_has_the_limit_live(deployed: Deployed) -> None:
    assert deployed.first.code == 0, deployed.first.output[-3000:]
    assert live(deployed.moto) == "5"


def test_a_cut_after_the_apply_is_finished_by_the_next_run(deployed: Deployed) -> None:
    cut = run_with_yes(deployed.sandbox, args(6), stop_after="apply")
    assert cut.code == 3, cut.output[-3000:]
    assert live(deployed.moto) == "5"
    asked = deployed.health.asked
    done = run_with_yes(deployed.sandbox, args(6))
    assert done.code == 0, done.output[-3000:]
    assert "Putting the API's new settings live." in done.output
    assert "now serves version" in done.output
    assert "HTTP 200, version test" in done.output
    assert deployed.health.asked > asked
    assert live(deployed.moto) == "6"


def test_a_run_killed_between_the_publish_and_the_alias_move_is_finished_by_the_next(
    deployed: Deployed,
) -> None:
    moto = deployed.moto
    moto.hold("lambda:UpdateAlias")
    terminal = Terminal(deployed.sandbox, args(7))
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    moto.wait_held("lambda:UpdateAlias")
    terminal.process.kill()
    terminal.finish()
    moto.release("lambda:UpdateAlias", abandon=True)
    assert live(moto) == "6"
    done = run_with_yes(deployed.sandbox, args(7))
    assert done.code == 0, done.output[-3000:]
    assert "Putting the API's new settings live." in done.output
    assert live(moto) == "7"


def test_a_cut_after_the_alias_moved_leaves_nothing_to_publish(deployed: Deployed) -> None:
    cut = run_with_yes(deployed.sandbox, args(8), stop_after="published")
    assert cut.code == 3, cut.output[-3000:]
    assert live(deployed.moto) == "8"
    done = run_with_yes(deployed.sandbox, args(8))
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output
    assert "Putting the API's new settings live." not in done.output


def test_a_failed_health_check_moves_the_alias_back_and_the_machine_is_still_reported(
    deployed: Deployed,
) -> None:
    deployed.health.status = 500
    failed = run_with_yes(deployed.sandbox, args(9))
    assert failed.code == 1, failed.output[-3000:]
    assert "was rejected (HTTP 500)" in failed.output
    assert "the live API still serves the old ones" in failed.output
    assert "Worker: it last beat at" in failed.output
    assert live(deployed.moto) == "8"
    deployed.health.status = 200
    done = run_with_yes(deployed.sandbox, args(9))
    assert done.code == 0, done.output[-3000:]
    assert live(deployed.moto) == "9"


def test_code_that_was_rejected_is_never_published_with_new_settings(deployed: Deployed) -> None:
    moto = deployed.moto
    lam = moto.client("lambda")
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("relay_api/handler.py", "def handler(event, context): ...\n")
    package = Path(__file__).resolve().parents[3] / "dist" / "relay-api.zip"
    lam.update_function_code(FunctionName="relay-api", ZipFile=other.getvalue())
    try:
        refused = run_with_yes(deployed.sandbox, args(10))
        assert refused.code == 1, refused.output[-3000:]
        assert "is not the code its live alias serves" in refused.output
        assert "deploy_api.py --zip dist/relay-api.zip" in refused.output
        assert "Type yes" not in refused.output
        assert live(moto) == "9"
    finally:
        lam.update_function_code(FunctionName="relay-api", ZipFile=package.read_bytes())
