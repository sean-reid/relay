"""`update` with advice repositories: a name added and kept by a later update without the flag."""

import pytest
from an_install import READ_ARGS
from domain_world import clean, stored, variables
from down_world import CONFIRM
from stand_in_state import Standard
from update_support import API, Installed, advice_applied, current_of, update

from stand_in_world import run_without_terminal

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


def test_every_repository_with_an_opt_out_is_shown_applied_kept_turned_off_and_removed(
    installed: Installed,
) -> None:
    def environment() -> dict[str, str]:
        found = installed.moto.client("lambda").get_function_configuration(FunctionName=API)
        return dict(found["Environment"]["Variables"])

    assert "RELAY_ROUTING_ALL_REPOSITORIES" not in environment()
    flags = ["--advice-all-repositories", "--no-advice-repository", ADD]
    done = update(installed, *flags, "--advice-daily-limit", "9")
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes")[0]
    assert f"Advice is recorded for every repository, except {ADD}." in screen
    assert "500 -> 9 an owner a day" in screen
    assert variables(installed.sandbox)["routing_all_repositories"] is True
    assert stored(installed.moto)["advice_all_repositories"] is True
    found = environment()
    assert found["RELAY_ROUTING_ALL_REPOSITORIES"] == "1"
    assert found["RELAY_ROUTING_EXCLUDED_REPOSITORIES"] == ADD
    assert found["RELAY_ROUTING_DAILY_LIMIT"] == "9"

    again = update(installed)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change" in again.output

    off = update(installed, "--no-advice-all-repositories")
    assert off.code == 0, clean(off.output)[-3000:]
    assert "Advice is recorded only for the listed repositories." in clean(off.output)
    assert "RELAY_ROUTING_ALL_REPOSITORIES" not in environment()
    assert "advice_all_repositories" not in stored(installed.moto)
    assert stored(installed.moto)["advice_excluded"] == [ADD]

    removed = run_without_terminal(installed.sandbox, [*READ_ARGS, *CONFIRM], command="down")
    assert removed.code == 0, clean(removed.output)[-3000:]
