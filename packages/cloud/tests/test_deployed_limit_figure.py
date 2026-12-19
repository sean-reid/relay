"""After a failed run, the screens name the deployed token limit as the figure they change from."""

import pytest
from deployed_figures import fail, go
from domain_world import stored
from stand_in_state import Standard
from update_support import Installed, current_of, limit_applied

pytestmark = pytest.mark.tofu

LIMIT = "--github-hourly-limit"


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


@pytest.mark.parametrize(
    ("run", "row"), [("up", "Token limit: 25 an hour, from 10."), ("update", "10 -> 25 an hour")]
)
def test_a_retry_with_no_flag_shows_the_change_from_the_deployed_limit(
    installed: Installed, run: str, row: str
) -> None:
    fail(installed, run, LIMIT, "25")
    assert stored(installed.moto)["broker_hourly_limit"] == 25

    screen, _ = go(installed, run)
    assert row in screen
    assert limit_applied(installed) == "25"


@pytest.mark.parametrize("run", ["up", "update"])
def test_a_retry_with_the_old_limit_shows_no_change_and_stores_it(
    installed: Installed, run: str
) -> None:
    fail(installed, run, LIMIT, "25")

    screen, out = go(installed, run, LIMIT, "10")
    assert "Token limit" not in screen
    assert "Nothing to change" in out
    assert limit_applied(installed) == "10"
    assert "broker_hourly_limit" not in stored(installed.moto)

    screen, _ = go(installed, "update")
    assert "Token limit" not in screen
    assert limit_applied(installed) == "10"
