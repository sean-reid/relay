"""`update` with advice repositories: replacing the stored list and clearing it."""

import pytest
from domain_world import clean, stored, variables
from stand_in_state import Standard
from update_support import Installed, advice_applied, current_of, update

pytestmark = pytest.mark.tofu

ADD = "octo-org/proofs"


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def test_clear_empties_the_list_and_clear_with_a_name_replaces_it(installed: Installed) -> None:
    assert update(installed, "--advice-repository", "a/b,c/d").code == 0
    assert advice_applied(installed) == "a/b,c/d"

    replaced = update(installed, "--clear-advice-repositories", "--advice-repository", ADD)
    assert replaced.code == 0, clean(replaced.output)[-3000:]
    assert advice_applied(installed) == ADD
    assert stored(installed.moto)["advice_repositories"] == [ADD]

    cleared = update(installed, "--clear-advice-repositories")
    assert cleared.code == 0, clean(cleared.output)[-3000:]
    assert f"{ADD} -> none" in clean(cleared.output)
    assert "routing_repositories" not in variables(installed.sandbox)
    assert stored(installed.moto)["advice_repositories"] == []
    assert advice_applied(installed) == ""
