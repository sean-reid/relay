"""After a failed run, `update` names the deployed advice list as the figure it changes from."""

import pytest
from deployed_figures import fail, go
from domain_world import stored
from stand_in_state import Standard
from update_support import Installed, advice_applied, current_of

pytestmark = pytest.mark.tofu

ADVICE = "--advice-repository"
REPOSITORY = "octo-org/proofs"


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def test_a_retry_after_a_failed_advice_list_shows_it_as_new(installed: Installed) -> None:
    fail(installed, "update", ADVICE, REPOSITORY)
    assert stored(installed.moto)["advice_repositories"] == [REPOSITORY]

    screen, _ = go(installed, "update")
    assert f"none -> {REPOSITORY}" in screen
    assert advice_applied(installed) == REPOSITORY


def test_a_retry_that_clears_a_failed_advice_list_shows_no_change(installed: Installed) -> None:
    fail(installed, "update", ADVICE, REPOSITORY)

    screen, _ = go(installed, "update", "--clear-advice-repositories")
    assert "Advice repositories" not in screen
    assert stored(installed.moto)["advice_repositories"] == []
    assert advice_applied(installed) == ""
