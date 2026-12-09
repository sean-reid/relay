"""`down` for a stack's install after its first run: the pool as secure as it was, `status` and a
second `down` before the owner's apply, a check that is denied, the apply that stops at
prevent_destroy while the block is there, and an apply that leaves the block in and puts the
settings back, which the next run turns off again."""

import pytest
from down_world import pool_settings, versions
from finish_world import Applied
from stack_down import (
    PROFILE,
    applied_ok,
    data_buckets,
    down,
    fresh,
    machine,
    outputs_of,
    snapshot,
    stack_run,
)

from stand_in_world import Moto, run_without_terminal

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    return fresh(stand_in_server, tmp_path_factory)


def test_what_the_first_run_leaves_is_off_and_what_an_apply_with_the_block_puts_back_goes_off_again(
    applied: Applied,
) -> None:
    moto, values = applied.moto, applied.values
    pool_before = pool_settings(moto, values["user_pool_id"])
    assert pool_before["sent"]["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert pool_before["authenticator"]["SoftwareTokenMfaConfiguration"] == {"Enabled": True}

    first = down(applied, *outputs_of(applied))
    assert first.code == 3, first.output[-3000:]
    assert "Delete the module block that calls relay" in first.output
    assert snapshot(moto, applied) == {
        "rule": "DISABLED",
        "concurrency": 0,
        "table": False,
        "pool": "INACTIVE",
    }
    assert machine(moto, applied) == "stopped"
    assert pool_settings(moto, values["user_pool_id"]) == pool_before
    half = run_without_terminal(applied.sandbox, PROFILE, command="status")
    assert "A removal of this install is half done." in half.output
    assert len(data_buckets(moto)) == 4
    assert [versions(moto, b) for b in data_buckets(moto)] == [0] * 4

    refused = down(applied, "--cancel")
    assert refused.code == 1
    assert "can no longer be cancelled" in refused.output

    mark = len(moto.writes())
    waiting = down(applied)
    assert waiting.code == 1, waiting.output[-3000:]
    assert "Not gone yet:" in waiting.output
    assert "has not happened, or it did not finish" in " ".join(waiting.output.split())
    assert moto.writes()[mark:] == []
    moto.deny("dynamodb:DescribeTable")
    try:
        denied = down(applied)
    finally:
        moto.allow("dynamodb:DescribeTable")
    assert denied.code == 1, denied.output[-2000:]
    assert "I couldn't check what is left" in denied.output
    assert moto.writes()[mark:] == []
    destroy = stack_run(applied, "apply", "-destroy", "-auto-approve")
    assert destroy.returncode != 0
    assert "prevent_destroy" in destroy.stderr

    applied_ok(applied)
    assert snapshot(moto, applied)["rule"] == "ENABLED"
    again = down(applied)
    assert again.code == 3, again.output[-3000:]
    assert "put back the schedule that wakes the worker" in again.output
    assert snapshot(moto, applied)["rule"] == "DISABLED"
    assert snapshot(moto, applied)["table"] is False
    assert pool_settings(moto, values["user_pool_id"]) == pool_before
