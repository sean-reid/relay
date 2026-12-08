"""A removal that is cancelled, and killed: the last two kills and a refused lift, with the real
commands, real OpenTofu and the stand-in. The first ones are in test_down_cancel.py. The cases are
in support/down_cancel.py."""

import pytest
from an_install import Installed
from down_cancel import KILLS, check_a_refused_lift, check_killed_then_cancelled, install_for_cancel

from stand_in_world import Moto

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def shared(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    return install_for_cancel(stand_in_server, tmp_path_factory)


@pytest.mark.parametrize(("action", "after"), KILLS[2:])
def test_killed_at_each_group_then_cancelled_and_set_up_again_every_setting_is_as_it_was(
    shared: Installed, action: str, after: str
) -> None:
    check_killed_then_cancelled(shared, action, after)


def test_a_refused_lift_leaves_every_file_and_cancel_and_up_leave_the_install_as_it_was(
    shared: Installed,
) -> None:
    check_a_refused_lift(shared)
