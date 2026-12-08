"""The end of `down`: the keys outside the state, this install's files, the check of what is left
in AWS, and the state bucket last. The real command, real OpenTofu, the stand-in.

The first test cuts the command after every step of that end and runs it again. The second keeps
the App's key, is refused by the check once, and finishes on a rerun that remembers the choice."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from an_install import ARGS, READ_ARGS, STATE_BUCKET, Installed, install
from app_github import FakeGitHub
from botocore.exceptions import ClientError
from down_world import CONFIRM, down, left

from relay_cloud import down_params, github_params, settings
from relay_cloud.github_calls import AppKey
from stand_in_world import ACCOUNT, Moto, Terminal, run_without_terminal

pytestmark = pytest.mark.tofu

APP_URL = "settings/apps/relay-bot"
QUESTION = "Keep the GitHub App's key for a later install? [y/N]"


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    yield fake
    fake.stop()


def prepared(stand_in_server: Moto, parent: Path, github: FakeGitHub) -> Installed:
    installed = install(stand_in_server, parent)
    installed.sandbox.env["RELAY_TEST_APP_GITHUB"] = github.url
    ssm = installed.moto.client("ssm")
    made = github.make_app("relay-bot", "owner")
    github_params.store(ssm, AppKey(str(made.app_id), made.pem.encode()), github_params.Stored())
    for name in down_params.SECRETS[1:]:
        ssm.put_parameter(Name=name, Value="x", Type="SecureString")
    return installed


def secrets(installed: Installed) -> set[str]:
    return set(down_params.names(installed.moto.client("ssm")))


def keys(installed: Installed) -> list[str]:
    found = installed.moto.client("s3").list_object_versions(Bucket=STATE_BUCKET)
    return sorted({v["Key"] for v in (*found.get("Versions", []), *found.get("DeleteMarkers", []))})


def gone(installed: Installed) -> bool:
    try:
        installed.moto.client("s3").head_bucket(Bucket=STATE_BUCKET)
    except ClientError:
        return True
    return False


def test_cut_after_every_step_of_the_end_and_run_again_nothing_but_the_sign_in_is_left(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory, github: FakeGitHub
) -> None:
    installed = prepared(stand_in_server, tmp_path_factory.mktemp("rest"), github)
    moto, home = installed.moto, installed.sandbox.home / ".relay"
    tag = f"{ACCOUNT}-us-west-2-relay"
    other = home / f"env.{tag}"
    other.write_text("RELAY_API_URL=https://another.example.test\n")
    (home / "auth").mkdir(exist_ok=True)
    (home / "auth" / "tokens").write_text("signed in")
    (home / "notes").write_text("mine")
    moto.beats = False
    assert (home / "env").exists()
    assert (home / "cloud" / tag).is_dir()

    terminal = Terminal(installed.sandbox, READ_ARGS, "destroyed", command="down")
    terminal.wait_for(QUESTION)
    terminal.send("n")
    terminal.wait_for(f"Type the account number {ACCOUNT} to go ahead")
    shown = terminal.output.replace("\r", "")
    terminal.send(ACCOUNT)
    done = terminal.finish()
    assert done.code == 3, done.output
    assert "The GitHub App's key stays in AWS" not in shown
    assert " and the GitHub App's key.\n" in shown
    assert (
        f"The GitHub App 'relay-bot' on GitHub. relay can't delete it. Its settings: {github.url}/{APP_URL}"
        in shown
    )
    assert "The files of this install under ~/.relay on this computer." in shown
    assert "-tfstate-" in shown
    assert ", last." in shown
    assert not left(moto)["tables"]
    assert secrets(installed) >= {*down_params.SECRETS, *down_params.APP}
    count = len(secrets(installed))
    assert (home / "env").exists()

    done = down(installed, stop="parameters")
    assert done.code == 3, done.output
    assert "A removal of this install began on" in done.output
    assert f"Removed {count} parameters from Parameter Store." in done.output
    assert secrets(installed) == set()
    assert (home / "env").exists()

    done = down(installed, stop="files")
    assert done.code == 3, done.output
    assert "Removed 0 parameters from Parameter Store." in done.output
    assert f"Removed {home / 'env'}." in done.output
    assert f"Left {other} alone: it is not the settings this install printed." in done.output
    assert not (home / "env").exists()
    assert other.exists()
    assert (home / "cloud" / tag).is_dir()

    done = down(installed, stop="checked")
    assert done.code == 3, done.output
    assert (home / "cloud" / tag).is_dir()
    assert keys(installed) != []

    done = down(installed, stop="local")
    assert done.code == 3, done.output
    assert not (home / "cloud" / tag).exists()
    assert (home / "cloud" / "plugins").is_dir()

    done = down(installed, stop="objects")
    assert done.code == 3, done.output
    assert keys(installed) == [settings.STATE_KEY, settings.KEY, settings.REMOVING_KEY]
    refused = run_without_terminal(installed.sandbox, ARGS, command="up")
    assert refused.code == 1, refused.output
    assert "A removal of this install is half done in account" in refused.output

    done = down(installed, stop="state")
    assert done.code == 3, done.output
    assert keys(installed) == [settings.KEY, settings.REMOVING_KEY]

    done = down(installed, stop="settings")
    assert done.code == 3, done.output
    assert keys(installed) == [settings.REMOVING_KEY]

    done = down(installed, stop="marker")
    assert done.code == 3, done.output
    assert keys(installed) == []
    assert not gone(installed)
    assert "open " + github.url in done.output

    moto.forget_calls()
    wrong = down(installed, "--confirm-account", "999999999999")
    assert wrong.code == 1, wrong.output
    assert "is empty and has no removal marker" in wrong.output
    assert "That wasn't the account number, so I changed nothing." in wrong.output
    assert not gone(installed)
    assert moto.writes() == []

    finished = down(installed)
    assert finished.code == 0, finished.output
    assert "Deleted the empty state bucket" in finished.output
    assert gone(installed)
    again = down(installed)
    assert again.code == 1
    assert "there is no state bucket" in again.output
    assert (home / "auth" / "tokens").read_text() == "signed in"
    assert (home / "notes").read_text() == "mine"
    assert other.exists()
    assert sorted(p.name for p in home.iterdir()) == sorted(
        ["auth", "cloud", f"env.{tag}", "notes"]
    )


def test_a_leftover_found_by_name_is_told_again_on_a_rerun_until_it_is_gone(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory, github: FakeGitHub
) -> None:
    installed = prepared(stand_in_server, tmp_path_factory.mktemp("kept"), github)
    moto = installed.moto
    moto.beats = False
    home = installed.sandbox.home / ".relay"
    tag = f"{ACCOUNT}-us-west-2-relay"
    ssm, iam = moto.client("ssm"), moto.client("iam")

    stopped = run_without_terminal(
        installed.sandbox,
        [*READ_ARGS, *CONFIRM, "--keep-github-app"],
        stop_after="destroyed",
        command="down",
    )
    assert stopped.code == 3, stopped.output[-3000:]
    assert "The GitHub App's key stays in AWS, as you asked." in stopped.output
    ssm.put_parameter(Name="/relay/secrets/other", Value="x", Type="SecureString")
    iam.create_role(
        RoleName="relay-api", AssumeRolePolicyDocument='{"Version":"2012-10-17","Statement":[]}'
    )

    for _ in range(2):
        refused = down(installed)
        assert refused.code == 1, refused.output[-3000:]
        assert "Something else made it" not in refused.output
        assert "Not clean. Still in account" in refused.output
        assert "the IAM role relay-api" in refused.output
        assert "the parameter /relay/secrets/other" in refused.output
        assert f"I kept the state bucket {STATE_BUCKET}." in refused.output
        assert not gone(installed)
        assert secrets(installed) == {*down_params.APP, "/relay/secrets/other"}
    marker = installed.marker()
    assert marker is not None
    assert marker.keep_app_key is True
    assert marker.app_name == "relay-bot"

    iam.delete_role(RoleName="relay-api")
    ssm.delete_parameter(Name="/relay/secrets/other")
    finished = down(installed)
    assert finished.code == 0, finished.output[-3000:]
    assert "Removed. I checked " in finished.output
    assert "The GitHub App 'relay-bot' is still on GitHub. To delete it" in finished.output
    assert f"open {github.url}/{APP_URL}" in finished.output
    assert "Its key is still in Parameter Store, so the next relay-cloud up reuses it." in (
        finished.output
    )
    assert secrets(installed) == set(down_params.APP)
    assert gone(installed)
    assert not (home / "cloud" / tag).exists()
    assert (home / "cloud" / "plugins").is_dir()
    assert not (home / "env").exists()
