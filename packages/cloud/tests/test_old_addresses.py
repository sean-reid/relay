"""`update` and `down` on an install whose addresses have yet to move under module.relay."""

from pathlib import Path

import pytest
from old_install import (
    ARGS,
    NEW_RESOURCES,
    NOTICE,
    UPDATE_SCREEN,
    Installed,
    created_rows,
    infrastructure_rows,
    install_before_the_module,
    modules,
    resources_in_state,
    restore,
    updated_rows,
)

from aws_sandbox import REGION
from stand_in_world import (
    ACCOUNT,
    Moto,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu

UPDATES = {
    "aws_apigatewayv2_stage.default": "route_settings",
    "aws_cloudwatch_metric_alarm.broker_errors[0]": "alarm_description",
    "aws_cloudwatch_metric_alarm.broker_refusals[0]": "alarm_description",
    "aws_iam_role_policy.api": "policy",
    "aws_iam_role_policy.notify[0]": "policy",
    "aws_iam_role_policy.worker[0]": "policy",
    "aws_lambda_function.api": "environment",
    "aws_lambda_function.broker[0]": "environment",
    "aws_lambda_function.notify[0]": "environment, timeout",
}


@pytest.fixture(scope="module")
def installed(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    return install_before_the_module(stand_in_server, tmp_path_factory)


def test_update_moves_the_addresses_of_an_install_made_before_the_module_and_creates_what_is_new(
    installed: Installed,
) -> None:
    restore(installed)
    ec2 = installed.moto.client("ec2")
    machine = [
        i["InstanceId"] for r in ec2.describe_instances()["Reservations"] for i in r["Instances"]
    ]
    ec2.stop_instances(InstanceIds=machine)
    args = ["--profile", "stand-in", "--region", REGION]
    done = run_with_yes(installed.sandbox, args, command="update")
    assert done.code == 0, done.output[-3000:]
    assert UPDATE_SCREEN in done.output
    assert f"{len(UPDATES)} to update, {len(NEW_RESOURCES)} to create, 0 to delete" in done.output
    assert infrastructure_rows(done.output) == {
        **created_rows(NEW_RESOURCES),
        **updated_rows(UPDATES),
    }
    assert NOTICE not in done.output
    assert modules(installed.moto) == {"module.relay"}
    again = run_with_yes(installed.sandbox, args, command="update")
    assert again.code == 0, again.output[-3000:]
    assert "Nothing to change" in again.output
    assert UPDATE_SCREEN not in again.output


def test_update_asks_before_it_moves_the_addresses_and_a_no_changes_nothing(
    installed: Installed,
) -> None:
    restore(installed)
    args = ["--profile", "stand-in", "--region", REGION]
    refused = run_with_yes(installed.sandbox, args, command="update", answer="no")
    assert refused.code == 1, refused.output[-3000:]
    assert UPDATE_SCREEN in refused.output
    assert NOTICE not in refused.output
    assert modules(installed.moto) == {None}


def test_outputs_for_an_install_that_up_looks_after_are_refused_without_a_question_or_a_write(
    installed: Installed, tmp_path: Path
) -> None:
    file = tmp_path / "outputs.json"
    file.write_text("{}")
    mark = len(installed.moto.writes())
    done = run_without_terminal(
        installed.sandbox,
        ["--profile", "stand-in", "--region", REGION, "--outputs", str(file)],
        command="update",
    )
    assert done.code == 1, done.output[-2000:]
    text = " ".join(done.output.split())
    assert (
        "`up` looks after this install's infrastructure itself, so --outputs does not apply" in text
    )
    assert "Type yes" not in done.output
    assert installed.moto.writes()[mark:] == []


@pytest.mark.parametrize("command", ["up", "update"])
def test_a_move_that_is_all_there_is_is_refused_without_a_terminal_and_the_state_stays(
    installed: Installed, command: str
) -> None:
    restore(installed)
    args = ARGS if command == "up" else ["--profile", "stand-in", "--region", REGION]
    mark = len(installed.moto.writes())
    done = run_without_terminal(installed.sandbox, args, command=command)
    assert done.code == 1, done.output[-2000:]
    assert "no terminal to type yes in" in " ".join(done.output.split())
    assert NOTICE not in done.output
    assert modules(installed.moto) == {None}
    assert installed.moto.writes()[mark:] == []


DOWN = ["--profile", "stand-in", "--region", REGION]
WRONG = ["--confirm-account", "000000000000"]


def test_down_checks_an_install_with_old_addresses_before_and_after_the_move(
    installed: Installed,
) -> None:
    ec2 = installed.moto.client("ec2")
    ids = [
        i["InstanceId"] for r in ec2.describe_instances()["Reservations"] for i in r["Instances"]
    ]
    ec2.stop_instances(InstanceIds=ids)
    for moved in (False, True):
        restore(installed)
        if moved:
            done = run_with_yes(installed.sandbox, ARGS)
            assert done.code in (0, 1), done.output[-2000:]
            assert modules(installed.moto) == {"module.relay"}
        refused = run_without_terminal(installed.sandbox, [*DOWN, *WRONG], command="down")
        assert refused.code == 1, refused.output[-3000:]
        assert f"Remove relay from AWS account {ACCOUNT}" in refused.output
        assert "That wasn't the account number, so I changed nothing." in refused.output
        assert modules(installed.moto) == ({"module.relay"} if moved else {None})


def test_down_removes_an_install_with_old_addresses_while_the_move_is_pending(
    installed: Installed,
) -> None:
    restore(installed)
    ec2 = installed.moto.client("ec2")
    ids = [
        i["InstanceId"] for r in ec2.describe_instances()["Reservations"] for i in r["Instances"]
    ]
    ec2.stop_instances(InstanceIds=ids)
    count = resources_in_state(installed.moto)
    done = run_without_terminal(
        installed.sandbox, [*DOWN, "--confirm-account", ACCOUNT], command="down"
    )
    assert done.code == 0, done.output[-3000:]
    assert f"Removing {count} resources" in done.output
    assert installed.moto.client("dynamodb").list_tables()["TableNames"] == []
    assert installed.moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"] == []
