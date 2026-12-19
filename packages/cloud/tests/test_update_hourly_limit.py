"""`update` with the token function's hourly limit: set, kept, set back, refused, old settings."""

import json

import pytest
from domain_world import clean, stored, variables
from stand_in_state import Standard
from update_support import (
    STATE_BUCKET,
    Installed,
    current_of,
    limit_applied,
    refused,
    settings_versions,
    update,
)

pytestmark = pytest.mark.tofu

FLAG = "--github-hourly-limit"


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def test_a_limit_is_shown_applied_kept_and_set_back(installed: Installed) -> None:
    assert limit_applied(installed) == "10"
    assert "broker_hourly_limit" not in variables(installed.sandbox)
    assert "broker_hourly_limit" not in stored(installed.moto)

    done = update(installed, FLAG, "25")
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes")[0]
    assert "Token limit" in screen
    assert "10 -> 25 an hour" in screen
    assert variables(installed.sandbox)["broker_hourly_limit"] == 25
    assert stored(installed.moto)["broker_hourly_limit"] == 25
    assert limit_applied(installed) == "25"

    again = update(installed)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change" in again.output
    assert variables(installed.sandbox)["broker_hourly_limit"] == 25
    assert stored(installed.moto)["broker_hourly_limit"] == 25
    assert limit_applied(installed) == "25"

    back = update(installed, FLAG, "10")
    assert back.code == 0, clean(back.output)[-3000:]
    assert "25 -> 10 an hour" in clean(back.output)
    assert "broker_hourly_limit" not in variables(installed.sandbox)
    assert "broker_hourly_limit" not in stored(installed.moto)
    assert limit_applied(installed) == "10"


def test_declining_the_confirmation_leaves_the_stored_limit_as_it_was(
    installed: Installed,
) -> None:
    assert update(installed, FLAG, "25").code == 0

    declined = update(installed, FLAG, "40", answer="no")
    assert declined.code == 1, clean(declined.output)[-3000:]
    assert "25 -> 40 an hour" in clean(declined.output)
    assert "You didn't type yes, so I changed nothing." in declined.output
    assert variables(installed.sandbox)["broker_hourly_limit"] == 25
    assert stored(installed.moto)["broker_hourly_limit"] == 25
    assert limit_applied(installed) == "25"


@pytest.mark.parametrize("value", ["0", "61", "-3", "2.5", "many", ""])
def test_a_bad_value_is_refused_before_anything_is_written(
    installed: Installed, value: str
) -> None:
    refused(installed, "is not a whole number from 1 to 60", FLAG, value)
    assert "broker_hourly_limit" not in stored(installed.moto)
    assert limit_applied(installed) == "10"


def test_a_settings_file_from_before_the_limit_reads_as_ten_and_is_not_rewritten(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    old = {k: v for k, v in stored(installed.moto).items() if k != "broker_hourly_limit"}
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/platform.json", Body=json.dumps(old))
    versions = settings_versions(installed)

    done = update(installed)
    assert done.code == 0, clean(done.output)[-3000:]
    assert "Nothing to change" in done.output
    assert settings_versions(installed) == versions
    assert limit_applied(installed) == "10"
