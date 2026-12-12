"""`update` with advice repositories: adding to the stored list, keeping it when the flag is left
out, clearing it, and a bad name refused before anything is written."""

import json

import pytest
from domain_world import clean, stored, variables
from stand_in_state import Standard
from update_support import STATE_BUCKET, Installed, current_of, refused, update

pytestmark = pytest.mark.tofu

ADD = "octo-org/proofs"


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def applied(i: Installed) -> str:
    config = i.moto.client("lambda").get_function_configuration(FunctionName="relay-api")
    return str(config["Environment"]["Variables"]["RELAY_ROUTING_REPOSITORIES"])


def test_an_install_made_without_the_flag_has_an_empty_list(installed: Installed) -> None:
    assert stored(installed.moto)["advice_repositories"] == []
    assert applied(installed) == ""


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
    assert applied(installed) == ADD

    more = update(installed, "--advice-repository", "a/b")
    assert more.code == 0, clean(more.output)[-3000:]
    assert f"{ADD} -> {ADD}, a/b" in clean(more.output)
    assert applied(installed) == f"{ADD},a/b"

    again = update(installed)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change" in again.output
    assert variables(installed.sandbox)["routing_repositories"] == [ADD, "a/b"]
    assert stored(installed.moto)["advice_repositories"] == [ADD, "a/b"]
    assert applied(installed) == f"{ADD},a/b"


def test_clear_empties_the_list_and_clear_with_a_name_replaces_it(installed: Installed) -> None:
    assert update(installed, "--advice-repository", "a/b,c/d").code == 0
    assert applied(installed) == "a/b,c/d"

    replaced = update(installed, "--clear-advice-repositories", "--advice-repository", ADD)
    assert replaced.code == 0, clean(replaced.output)[-3000:]
    assert applied(installed) == ADD
    assert stored(installed.moto)["advice_repositories"] == [ADD]

    cleared = update(installed, "--clear-advice-repositories")
    assert cleared.code == 0, clean(cleared.output)[-3000:]
    assert f"{ADD} -> none" in clean(cleared.output)
    assert "routing_repositories" not in variables(installed.sandbox)
    assert stored(installed.moto)["advice_repositories"] == []
    assert applied(installed) == ""


def test_a_bad_name_is_refused_before_anything_is_written(installed: Installed) -> None:
    refused(installed, "'sean-reid' is not owner/name", "--advice-repository", "sean-reid")
    refused(installed, "'a/b/c' is not owner/name", "--advice-repository", f"{ADD},a/b/c")
    assert stored(installed.moto)["advice_repositories"] == []
    assert applied(installed) == ""


def settings_versions(i: Installed) -> int:
    found = i.moto.client("s3").list_object_versions(
        Bucket=STATE_BUCKET, Prefix="settings/platform.json"
    )
    return len(found["Versions"])


def test_a_run_cut_before_the_apply_is_finished_by_an_update_without_the_flag(
    installed: Installed,
) -> None:
    cut = update(installed, "--advice-repository", ADD, stop="advice")
    assert cut.code == 3, clean(cut.output)[-3000:]
    assert stored(installed.moto)["advice_repositories"] == [ADD]
    assert applied(installed) == ""

    done = update(installed)
    assert done.code == 0, clean(done.output)[-3000:]
    assert applied(installed) == ADD
    assert variables(installed.sandbox)["routing_repositories"] == [ADD]
    assert stored(installed.moto)["advice_repositories"] == [ADD]


def test_a_settings_file_from_before_the_list_reads_as_empty_and_is_not_rewritten(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    old = {k: v for k, v in stored(installed.moto).items() if k != "advice_repositories"}
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/platform.json", Body=json.dumps(old))
    versions = settings_versions(installed)

    done = update(installed)
    assert done.code == 0, clean(done.output)[-3000:]
    assert "Nothing to change" in done.output
    assert settings_versions(installed) == versions
    assert "advice_repositories" not in stored(installed.moto)


def test_a_name_that_differs_only_in_case_is_not_added_twice(installed: Installed) -> None:
    assert update(installed, "--advice-repository", "a/one").code == 0
    versions = settings_versions(installed)
    done = update(installed, "--advice-repository", "A/ONE")
    assert done.code == 0, clean(done.output)[-3000:]
    assert "Nothing to change" in done.output
    assert settings_versions(installed) == versions
    assert stored(installed.moto)["advice_repositories"] == ["a/one"]
