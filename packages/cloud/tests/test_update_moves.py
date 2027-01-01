"""A full update of an install an older commit made, and the two checks that put a function
back. The install is made once per process and put back before each test."""

import json

import pytest
from old_install import NEW_RESOURCES, created_rows, infrastructure_rows, updated_rows
from update_support import (
    API,
    BASE,
    LIFECYCLE,
    NOTIFY,
    ORDER,
    STALE_PAGE,
    TOKEN,
    Installed,
    index_page,
    lifecycle_topic,
    machine_untouched,
    record,
    release_parameter,
    settings_file,
    settled,
    update,
    versions,
)

pytestmark = pytest.mark.tofu


UPDATES = {
    "aws_apigatewayv2_stage.default": "route_settings",
    "aws_cloudwatch_metric_alarm.broker_errors[0]": "alarm_description",
    "aws_cloudwatch_metric_alarm.broker_refusals[0]": "alarm_description",
    "aws_iam_role_policy.api": "policy",
    "aws_iam_role_policy.api_nudge[0]": "policy",
    "aws_iam_role_policy.controller": "policy",
    "aws_iam_role_policy.notify[0]": "policy",
    "aws_iam_role_policy.worker[0]": "policy",
    "aws_lambda_function.api": "environment",
    "aws_lambda_function.broker[0]": "environment",
    "aws_lambda_function.lifecycle[0]": "environment",
    "aws_s3_bucket_lifecycle_configuration.evidence": "rule",
    "aws_lambda_function.notify[0]": "environment, timeout",
}


@pytest.fixture
def installed(older: Installed) -> Installed:
    older.restore()
    return older


def test_the_screen_lists_every_change_and_a_no_changes_nothing(installed: Installed) -> None:
    mark = len(installed.moto.writes())
    declined = update(installed, answer="no")
    assert declined.code == 1, declined.output[-3000:]
    assert "You didn't type yes, so I changed nothing." in declined.output
    assert installed.moto.writes()[mark:] == []
    assert versions(installed.moto) == installed.old
    assert release_parameter(installed.moto) == BASE
    screen = declined.output.replace("\r", "")
    assert f"I will bring this install to commit {installed.head[:12]} of main." in screen
    assert (
        f"Infrastructure      {len(UPDATES)} to update, {len(NEW_RESOURCES)} to create, 0 to delete"
        in screen
    )
    assert infrastructure_rows(screen) == {**created_rows(NEW_RESOURCES), **updated_rows(UPDATES)}
    for label in ("Token function", "Lifecycle function", "Notify function", "API"):
        assert f"  {label}" in screen
    assert (
        f"Worker release      {installed.base[:12]} -> {installed.head[:12]}, from its next start"
        in screen
    )
    assert "Dashboard           1 file" in screen
    assert (
        "The worker isn't started, and your keys, GitHub App and answers stay as they are."
        in screen
    )
    assert "While idle: a CloudWatch alarm bills by the hour or the month." in screen
    assert "CodeBuild, per build minute" in screen
    assert "ECR, per GB stored" in screen
    positions = [
        screen.index(f"  {label:<20}")
        for label in (
            "Token function",
            "Lifecycle function",
            "Notify function",
            "Worker release",
            "API",
        )
    ]
    assert positions == sorted(positions)
    assert screen.index("Dashboard           1 file") > positions[-1]
    for gone in ("MB", "version 1", "proves", "just before the API"):
        assert gone not in screen


def test_a_full_update_moves_every_part_to_one_commit(installed: Installed) -> None:
    moto = installed.moto
    asked, mark = installed.health.asked, len(moto.calls())
    before = moto.client("ec2").describe_instances()["Reservations"][0]["Instances"][0]
    done = update(installed)
    assert done.code == 0, done.output[-4000:]
    out = done.output.replace("\r", "")
    settled(installed, dict.fromkeys(ORDER, True))
    sent = [call["action"] for call in moto.calls()[mark:]]
    assert sent.count("s3:CompleteMultipartUpload") == 2
    assert sent.count("lambda:UpdateFunctionCode") == 4
    assert "Uploading the API package, 22 MB." in out
    assert "Uploading the token function's package, 26 MB." in out
    assert release_parameter(moto) == installed.head
    assert settings_file(moto)["worker_release"] == installed.head
    assert settings_file(moto)["owner_email"] == "owner@example.com"
    assert settings_file(moto)["month_limit_usd"] == "7"
    assert index_page(moto) != STALE_PAGE
    assert lifecycle_topic(moto) != "arn:aws:sns:drifted"
    assert lifecycle_topic(moto, "live") != "arn:aws:sns:drifted"
    assert installed.health.asked > asked
    after = moto.client("ec2").describe_instances()["Reservations"][0]["Instances"][0]
    assert (after["InstanceId"], after["State"]["Name"], after["LaunchTime"]) == (
        before["InstanceId"],
        before["State"]["Name"],
        before["LaunchTime"],
    )
    machine_untouched(installed, mark)
    order = [
        out.index(text)
        for text in (
            f"Token function moved to {installed.head[:12]}.",
            f"Lifecycle function moved to {installed.head[:12]}.",
            f"Notify function moved to {installed.head[:12]}.",
            f"Worker release set to {installed.head[:12]}.",
            f"API moved to {installed.head[:12]}.",
            "Dashboard: 1 uploaded",
        )
    ]
    assert order == sorted(order)
    assert "BEHIND" not in out
    assert [record(moto, name) for name in ORDER] == [installed.head] * 4
    assert f"Everything is at {installed.head[:12]}, except that the worker machine" in out


def test_a_bad_api_is_rolled_back_and_the_report_says_what_runs_where(installed: Installed) -> None:
    installed.health.status = 500
    try:
        done = update(installed)
    finally:
        installed.health.status = 200
    assert done.code == 1, done.output[-4000:]
    out = done.output.replace("\r", "")
    settled(installed, {TOKEN: True, LIFECYCLE: False, NOTIFY: False, API: False})
    assert "was rejected (HTTP 500)" in out
    assert "I moved them back" in out
    assert "The token function stays on its new version, since it passed its check." in out
    assert f"  Token function      at {installed.head[:12]}" in out
    assert "  API                 BEHIND" in out
    assert "  Lifecycle function  BEHIND" in out
    assert "  Worker release      BEHIND" in out
    assert release_parameter(installed.moto) == BASE
    assert index_page(installed.moto) == STALE_PAGE
    done = update(installed)
    assert done.code == 0, done.output[-4000:]
    settled(installed, dict.fromkeys(ORDER, True))
    assert release_parameter(installed.moto) == installed.head


def test_a_bad_token_function_is_rolled_back_before_anything_else_moves(
    installed: Installed,
) -> None:
    installed.moto.set_answer(TOKEN, json.dumps({"refused": "internal_error"}))
    try:
        done = update(installed)
    finally:
        installed.moto.set_answer(TOKEN, None)
    assert done.code == 1, done.output[-4000:]
    out = done.output.replace("\r", "")
    settled(installed, dict.fromkeys(ORDER, False))
    assert f"{TOKEN} failed its check on the new package" in out
    assert 'it answered {"refused": "internal_error"}' in out
    assert f"I moved its live alias back to version {installed.old[TOKEN]}." in out
    assert "  Token function      BEHIND" in out
    assert release_parameter(installed.moto) == BASE
    done = update(installed)
    assert done.code == 0, done.output[-4000:]
    settled(installed, dict.fromkeys(ORDER, True))
