"""Refusals of `update`, every one with no write reaching the stand-in. They start from the
install this checkout made, put back before each test."""

import json

import pytest
from github_stand_in import shared_github
from older_commit import clone_at, git
from stand_in_state import Standard
from update_support import (
    RELEASE,
    STATE_BUCKET,
    Installed,
    current_of,
    drift,
    machine_id,
    refused,
    release_parameter,
    settings_file,
    update,
)

pytestmark = pytest.mark.tofu


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def test_an_install_that_is_not_there_is_refused(installed: Installed) -> None:
    refused(installed, "Nothing here was set up by relay-cloud up", "--name-prefix", "other")


def test_a_commit_that_is_not_on_main_is_refused_with_nothing_written(installed: Installed) -> None:
    github = shared_github()
    github.answers[installed.head] = "ahead"
    try:
        refused(installed, "is not on sean-reid/relay main")
    finally:
        github.answers.pop(installed.head)
    assert release_parameter(installed.moto) == installed.base


def test_an_unknown_installed_commit_is_refused_until_allowed(installed: Installed) -> None:
    ssm = installed.moto.client("ssm")
    ssm.put_parameter(Name=RELEASE, Value="0" * 40, Type="String", Overwrite=True)
    try:
        done = refused(installed, "which this checkout does not hold")
        assert "uv run relay-cloud update --allow-older" in done.output
    finally:
        ssm.put_parameter(Name=RELEASE, Value=installed.base, Type="String", Overwrite=True)


def test_an_older_commit_than_the_installed_one_is_refused_until_allowed(
    installed: Installed, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The install runs this checkout's commit, and the command is run from a checkout whose
    commit is the one before it."""
    ssm = installed.moto.client("ssm")
    earlier = git(installed.root, "rev-parse", "HEAD~1")
    clone = tmp_path_factory.mktemp("earlier") / "relay"
    released = clone_at(installed.root, clone, installed.head)
    git(clone, "reset", "-q", "--soft", earlier)
    ssm.put_parameter(Name=RELEASE, Value=installed.head, Type="String", Overwrite=True)
    try:
        done = refused(installed, "older than", released=released)
        assert f"which is older than {installed.head[:12]}" in done.output
        assert "uv run relay-cloud update --allow-older" in done.output
    finally:
        ssm.put_parameter(Name=RELEASE, Value=installed.base, Type="String", Overwrite=True)


def test_a_removal_in_progress_is_refused(installed: Installed) -> None:
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/removing.json", Body=b"{}")
    try:
        done = refused(installed, "A removal of this install is half done.")
        assert "I don't update an install being removed." in done.output
    finally:
        s3.delete_object(Bucket=STATE_BUCKET, Key="settings/removing.json")


def test_settings_that_another_command_wrote_are_refused(installed: Installed) -> None:
    s3 = installed.moto.client("s3")
    stored = settings_file(installed.moto)
    s3.put_object(
        Bucket=STATE_BUCKET,
        Key="settings/platform.json",
        Body=json.dumps(stored | {"created_by": "someone else"}),
    )
    try:
        refused(installed, "Nothing here was set up by relay-cloud up")
    finally:
        s3.put_object(Bucket=STATE_BUCKET, Key="settings/platform.json", Body=json.dumps(stored))


def test_a_plan_that_deletes_something_is_refused_with_nothing_written(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    key = "platform/terraform.tfstate"
    original = s3.get_object(Bucket=STATE_BUCKET, Key=key)["Body"].read()
    document = json.loads(original)
    document["resources"].append(
        {
            "mode": "managed",
            "type": "random_id",
            "name": "left_over",
            "provider": 'provider["registry.opentofu.org/hashicorp/random"]',
            "instances": [
                {
                    "schema_version": 0,
                    "attributes": {
                        "b64_std": "AAAAAA==",
                        "b64_url": "AAAAAA",
                        "byte_length": 4,
                        "dec": "0",
                        "hex": "00000000",
                        "id": "AAAAAA",
                        "keepers": None,
                        "prefix": None,
                    },
                    "sensitive_attributes": [],
                }
            ],
        }
    )
    document["serial"] += 1
    s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=json.dumps(document).encode())
    try:
        done = refused(installed, "would delete or replace 1 resource(s): random_id.left_over")
        assert "I never do that. I changed nothing." in done.output
    finally:
        s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=original)


def test_a_commit_file_that_cannot_be_read_stops_update_before_anything_changes(
    installed: Installed,
) -> None:
    moto = installed.moto
    moto.make_unreadable("settings/commits.json")
    mark = len(moto.writes())
    try:
        done = update(installed)
        written = moto.writes()[mark:]
    finally:
        moto.make_unreadable(None)
    assert done.code == 1, done.output[-3000:]
    assert "I couldn't read settings/commits.json" in done.output
    assert "Type yes" not in done.output
    assert written == [], written


def test_a_running_worker_is_refused_with_nothing_written(installed: Installed) -> None:
    drift(installed.moto)
    ec2 = installed.moto.client("ec2")
    ec2.start_instances(InstanceIds=[machine_id(installed.moto)])
    try:
        done = refused(installed, "is running. It takes a new release only when it next starts")
        assert "Try again once it has stopped" in done.output
        assert "uv run relay-cloud status" in done.output
    finally:
        ec2.stop_instances(InstanceIds=[machine_id(installed.moto)])


def test_going_back_is_said_on_the_screen_when_it_is_allowed(
    installed: Installed, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The install runs this checkout's commit, and the command is run from one before it."""
    drift(installed.moto)
    ssm = installed.moto.client("ssm")
    earlier = git(installed.root, "rev-parse", "HEAD~1")
    clone = tmp_path_factory.mktemp("back") / "relay"
    released = clone_at(installed.root, clone, installed.head)
    git(clone, "reset", "-q", "--soft", earlier)
    ssm.put_parameter(Name=RELEASE, Value=installed.head, Type="String", Overwrite=True)
    try:
        done = update(installed, "--allow-older", answer="no", released=released)
    finally:
        ssm.put_parameter(Name=RELEASE, Value=installed.base, Type="String", Overwrite=True)
    screen = done.output.replace("\r", "")
    assert "Going back, because you passed --allow-older: " in screen
    assert f"the worker release from {installed.head[:12]}" in screen
    assert "Older code may not read what newer code wrote." in screen
