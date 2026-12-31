"""`up` with advice repositories: the flags on a first install, what is shown, planned, stored and
applied, and a later run that keeps or clears them."""

import pytest
from domain_world import ARGS, clean, stored, variables

from aws_sandbox import Sandbox
from stand_in_world import Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

NAMED = ["--advice-repository", "octo-org/proofs", "--advice-repository", "a/b,c.d/e-f"]
LISTED = ["octo-org/proofs", "a/b", "c.d/e-f"]


def applied(moto: Moto) -> str:
    config = moto.client("lambda").get_function_configuration(FunctionName="relay-api")
    return str(config["Environment"]["Variables"]["RELAY_ROUTING_REPOSITORIES"])


def test_a_bad_name_is_refused_before_anything_is_made(world: tuple[Moto, Sandbox]) -> None:
    moto, sandbox = world
    done = run_without_terminal(sandbox, [*ARGS, "--advice-repository", "not-a-repository"])
    assert done.code == 1, done.output
    assert "--advice-repository 'not-a-repository' is not owner/name" in done.output
    assert "I changed nothing." in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []
    assert not (sandbox.home / ".relay").exists()


def test_the_list_is_shown_planned_stored_applied_kept_and_cleared(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    done = run_with_yes(sandbox, [*ARGS, *NAMED])
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes to go ahead")[0]
    assert "Advice repositories: octo-org/proofs, a/b, c.d/e-f." in screen
    assert variables(sandbox)["routing_repositories"] == LISTED
    assert stored(moto)["advice_repositories"] == LISTED
    assert applied(moto) == ",".join(LISTED)

    again = run_with_yes(sandbox, ARGS)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change: relay is already set up at" in again.output
    assert variables(sandbox)["routing_repositories"] == LISTED
    assert stored(moto)["advice_repositories"] == LISTED
    assert applied(moto) == ",".join(LISTED)

    cleared = run_with_yes(sandbox, [*ARGS, "--clear-advice-repositories"])
    assert cleared.code == 0, clean(cleared.output)[-3000:]
    assert f"Advice repositories: none, from {', '.join(LISTED)}." in clean(cleared.output)
    assert "routing_repositories" not in variables(sandbox)
    assert stored(moto)["advice_repositories"] == []
    assert applied(moto) == ""


def test_a_first_install_for_every_repository_says_so_and_keeps_it(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    flags = ["--advice-all-repositories", "--no-advice-repository", "octo-org/private"]
    done = run_with_yes(sandbox, [*ARGS, *flags])
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes to go ahead")[0]
    assert "Advice is recorded for every repository, except octo-org/private." in screen
    assert variables(sandbox)["routing_all_repositories"] is True
    assert variables(sandbox)["routing_excluded_repositories"] == ["octo-org/private"]
    assert stored(moto)["advice_all_repositories"] is True

    again = run_with_yes(sandbox, ARGS)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change: relay is already set up at" in again.output
    assert variables(sandbox)["routing_all_repositories"] is True
