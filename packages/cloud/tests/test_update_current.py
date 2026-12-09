"""`update` on an install this checkout made, which is already at its commit: what it notes,
replaces, reports and moves around a machine that is gone."""

import json

import pytest
from stand_in_state import Standard
from update_support import (
    API,
    ARGS,
    ORDER,
    STATE_BUCKET,
    Installed,
    current_of,
    drift,
    lifecycle_topic,
    live,
    machine_id,
    record,
    update,
)

from stand_in_world import run_with_yes

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def test_a_current_function_that_the_file_does_not_know_is_noted_without_a_yes(
    installed: Installed,
) -> None:
    moto = installed.moto
    moto.client("s3").delete_object(Bucket=STATE_BUCKET, Key="settings/commits.json")
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    assert "I noted in settings/commits.json that this code is commit" in done.output
    assert f"Nothing to change: every part is already at {installed.head[:12]}." in done.output
    assert "Type yes" not in done.output
    assert [record(moto, name) for name in ORDER] == [installed.head] * 4


def test_a_damaged_commit_file_is_replaced_by_update_and_by_up(installed: Installed) -> None:
    moto = installed.moto
    s3 = moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/commits.json", Body=b"{damaged")
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    assert "settings/commits.json was damaged, so I replaced it with a new one." in done.output
    assert [record(moto, name) for name in ORDER] == [installed.head] * 4
    drift(moto)
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/commits.json", Body=b"[1, 2")
    again = run_with_yes(
        installed.sandbox, [*ARGS, "--email", "owner@example.com", "--month-limit-usd", "5"]
    )
    assert again.code == 0, again.output[-3000:]
    assert "settings/commits.json was damaged, so I replaced it with a new one." in again.output
    body = s3.get_object(Bucket=STATE_BUCKET, Key="settings/commits.json")["Body"].read()
    known = {e["sha"]: e["commit"] for e in json.loads(body)["entries"]}
    assert known[live(moto)[API]["sha"]] == installed.head


def test_a_machine_that_is_gone_is_said_on_the_screen_and_does_not_stop_the_update(
    installed: Installed,
) -> None:
    drift(installed.moto)
    moto = installed.moto
    moto.client("ec2").terminate_instances(InstanceIds=[machine_id(moto)])
    done = update(installed)
    out = done.output.replace("\r", "")
    assert "is gone. Neither `update` nor `up` replaces a worker yet, so I move the rest." in out
    assert "started while I ran" not in out
    assert done.code == 0, out[-3000:]
    assert lifecycle_topic(installed.moto) != "arn:aws:sns:drifted"
