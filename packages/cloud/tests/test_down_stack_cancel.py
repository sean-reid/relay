"""`down --cancel` for a stack's install, and the stack's plan after it: the marker goes with the
cancel, `status` and `update` are normal again, and the stack's next apply puts back what the
removal had turned off."""

import pytest
from down_world import pool_settings
from finish_world import Applied, plan_code
from stack_down import (
    PROFILE,
    applied_ok,
    down,
    fresh,
    marker_of,
    outputs_of,
    snapshot,
    stack_run,
)

from stand_in_world import Moto, run_without_terminal

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    return fresh(stand_in_server, tmp_path_factory)


def test_a_cancel_deletes_the_marker_and_the_stacks_next_apply_puts_the_settings_back(
    applied: Applied,
) -> None:
    moto, values = applied.moto, applied.values
    before = snapshot(moto, applied)
    pool_before = pool_settings(moto, values["user_pool_id"])
    baseline = plan_code(applied.stack, moto, applied.sandbox, applied.data)

    cut = down(applied, *outputs_of(applied), stop="protections")
    assert cut.code == 3, cut.output[-3000:]
    assert "Your stack deletes this when you take the module block out of it" in cut.output
    assert "I can't destroy" not in cut.output
    assert snapshot(moto, applied)["rule"] == "DISABLED"
    assert pool_settings(moto, values["user_pool_id"]) == pool_before

    cancelled = down(applied, "--cancel")
    assert cancelled.code == 0, cancelled.output
    assert "Your stack's next apply puts back what the removal turned off." in cancelled.output
    assert "apply once more" in cancelled.output
    assert marker_of(moto) is None
    status = run_without_terminal(applied.sandbox, PROFILE, command="status")
    assert "half done" not in status.output
    updating = run_without_terminal(applied.sandbox, PROFILE, command="update")
    assert "being removed" not in updating.output

    assert plan_code(applied.stack, moto, applied.sandbox, applied.data) == 2
    shown = stack_run(applied, "plan").stdout
    assert "aws_cloudwatch_event_rule" in shown
    applied_ok(applied)
    assert snapshot(moto, applied) == before
    # The pool's update resets the authenticator app, so one more apply sets it again.
    assert plan_code(applied.stack, moto, applied.sandbox, applied.data) == 2
    applied_ok(applied)
    assert plan_code(applied.stack, moto, applied.sandbox, applied.data) == baseline
