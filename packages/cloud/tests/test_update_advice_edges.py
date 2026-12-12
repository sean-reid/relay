"""`update` with advice repositories: no flag, bad names, cut runs, old settings."""

import json

import pytest
from domain_world import clean, stored, variables
from stand_in_state import Standard
from update_support import (
    STATE_BUCKET,
    Installed,
    advice_applied,
    current_of,
    refused,
    settings_versions,
    update,
)

pytestmark = pytest.mark.tofu

ADD = "octo-org/proofs"


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def test_an_install_made_without_the_flag_has_an_empty_list(installed: Installed) -> None:
    assert stored(installed.moto)["advice_repositories"] == []
    assert advice_applied(installed) == ""


def test_a_bad_name_is_refused_before_anything_is_written(installed: Installed) -> None:
    refused(installed, "'sean-reid' is not owner/name", "--advice-repository", "sean-reid")
    refused(installed, "'a/b/c' is not owner/name", "--advice-repository", f"{ADD},a/b/c")
    assert stored(installed.moto)["advice_repositories"] == []
    assert advice_applied(installed) == ""


def test_a_run_cut_before_the_apply_is_finished_by_an_update_without_the_flag(
    installed: Installed,
) -> None:
    cut = update(installed, "--advice-repository", ADD, stop="advice")
    assert cut.code == 3, clean(cut.output)[-3000:]
    assert stored(installed.moto)["advice_repositories"] == [ADD]
    assert advice_applied(installed) == ""

    done = update(installed)
    assert done.code == 0, clean(done.output)[-3000:]
    assert advice_applied(installed) == ADD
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
