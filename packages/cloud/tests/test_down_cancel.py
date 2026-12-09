"""A removal that is cancelled, and killed, and run beside another: the real commands, real
OpenTofu, the stand-in. The first two kills and a `up` that stops are here; the rest are in
test_down_cancel_more.py. The cases are in support/down_cancel.py."""

import pytest
from an_install import Installed
from down_cancel import (
    KILLS,
    check_killed_then_cancelled,
    check_up_stops_before_its_apply,
    install_for_cancel,
)

from stand_in_world import Moto

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def shared(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    return install_for_cancel(stand_in_server, tmp_path_factory)


@pytest.mark.parametrize(("action", "after"), KILLS[:2])
def test_killed_at_each_group_then_cancelled_and_set_up_again_every_setting_is_as_it_was(
    shared: Installed, action: str, after: str
) -> None:
    check_killed_then_cancelled(shared, action, after)


def test_up_that_stops_before_its_apply_leaves_the_cancelled_marker_for_the_next_run(
    shared: Installed,
) -> None:
    check_up_stops_before_its_apply(shared)
