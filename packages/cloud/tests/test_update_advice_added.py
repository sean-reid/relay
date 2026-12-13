"""`update` with advice repositories: a name added and kept by a later update without the flag."""

import pytest
from domain_world import clean, stored, variables
from stand_in_state import Standard
from update_support import Installed, advice_applied, current_of, update

pytestmark = pytest.mark.tofu

ADD = "octo-org/proofs"


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def test_a_name_is_added_shown_applied_and_kept_by_an_update_without_the_flag(
    installed: Installed,
) -> None:
    done = update(installed, "--advice-repository", ADD)
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes")[0]
    assert f"Advice repositories none -> {ADD}" in screen
    assert "aws_lambda_function.api (environment" in screen
    assert variables(installed.sandbox)["routing_repositories"] == [ADD]
    assert stored(installed.moto)["advice_repositories"] == [ADD]
    assert advice_applied(installed) == ADD

    more = update(installed, "--advice-repository", "a/b")
    assert more.code == 0, clean(more.output)[-3000:]
    assert f"{ADD} -> {ADD}, a/b" in clean(more.output)
    assert advice_applied(installed) == f"{ADD},a/b"

    again = update(installed)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change" in again.output
    assert variables(installed.sandbox)["routing_repositories"] == [ADD, "a/b"]
    assert stored(installed.moto)["advice_repositories"] == [ADD, "a/b"]
    assert advice_applied(installed) == f"{ADD},a/b"
