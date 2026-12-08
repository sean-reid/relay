"""The end of `down` one part at a time, against the stand-in's AWS and a GitHub on loopback: the
App's key, the parameters outside the state, the env files, the check of what is left."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from app_github import FakeGitHub
from botocore.exceptions import ClientError

from aws_sandbox import Sandbox
from relay_cloud import down_app, down_check, down_params, emptying, envfile, github_params
from relay_cloud.aws import Connection
from relay_cloud.down_rest import is_empty
from relay_cloud.errors import CloudError
from relay_cloud.github_calls import AppInfo, AppKey
from relay_cloud.github_host import GitHubHost
from relay_cloud.removal import Marker
from relay_cloud.settings import KEY, REMOVING_KEY
from relay_cloud.standin import StandIn
from stand_in_world import Moto

ACCOUNT = "123456789012"
ENV = "RELAY_API_URL=https://api.example.test\nRELAY_CLI_CLIENT_ID=abc\n"


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    yield fake
    fake.stop()


def secret(ssm: Any, name: str) -> None:
    ssm.put_parameter(Name=name, Value="x", Type="SecureString")


def names(ssm: Any) -> set[str]:
    return set(down_params.names(ssm))


def stored_app(ssm: Any, github: FakeGitHub, owner: str = "owner") -> Any:
    made = github.make_app("relay-bot", owner)
    github_params.store(ssm, AppKey(str(made.app_id), made.pem.encode()), github_params.Stored())
    return made


def test_an_app_whose_key_is_stored_is_found_and_the_question_is_not_asked_without_a_terminal(
    world: tuple[Moto, Sandbox], github: FakeGitHub
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    host = GitHubHost(github.url, github.url)
    assert down_app.decide(ssm, host, False, None) == down_app.Choice(False)
    stored_app(ssm, github)
    choice = down_app.decide(ssm, host, False, None)
    assert choice == down_app.Choice(
        True, False, "relay-bot", f"{github.url}/settings/apps/relay-bot"
    )
    assert down_app.decide(ssm, host, True, None).keep is True


def test_an_organisations_app_is_at_the_organisations_address() -> None:
    host = GitHubHost()
    org = AppInfo("1", "relay-bot", "relay-bot", "acme", "Organization")
    assert down_app.settings_url(host, org) == (
        "https://github.com/organizations/acme/settings/apps/relay-bot"
    )
    me = AppInfo("1", "relay-bot", "relay-bot", "sean", "User")
    assert down_app.settings_url(host, me) == "https://github.com/settings/apps/relay-bot"


def test_a_removal_that_began_keeps_the_choice_it_began_with_and_asks_nothing(
    world: tuple[Moto, Sandbox], github: FakeGitHub
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    stored_app(ssm, github)
    marker = Marker("2026-12-01T00:00:00+00:00", ACCOUNT, "us-west-2", "relay", [])
    begun = Marker(
        **{**marker.__dict__, "keep_app_key": True, "app_name": "n", "app_url": "https://u"}
    )
    github.stop()
    host = GitHubHost(github.url, github.url)
    assert down_app.decide(ssm, host, False, begun) == down_app.Choice(True, True, "n", "https://u")


def test_a_key_that_cannot_be_looked_up_stops_a_removal_and_not_a_keep(
    world: tuple[Moto, Sandbox], github: FakeGitHub
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    stored_app(ssm, github)
    github.stop()
    host = GitHubHost(github.url, github.url)
    with pytest.raises(CloudError, match=r"pass --keep-github-app. I changed nothing."):
        down_app.decide(ssm, host, False, None)
    kept = down_app.decide(ssm, host, True, None)
    assert kept.keep is True
    assert kept.url == f"{github.url}/settings/apps"


def test_only_the_listed_names_go_and_the_apps_pair_stays_when_kept(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    for name in (*down_params.SECRETS, *down_params.APP, "/relay/secrets/other"):
        secret(ssm, name)
    assert sorted(down_params.remove(ssm, True)) == sorted(down_params.SECRETS)
    assert names(ssm) == {*down_params.APP, "/relay/secrets/other"}
    assert down_params.remove(ssm, False) == list(down_params.APP)
    assert names(ssm) == {"/relay/secrets/other"}
    assert down_params.remove(ssm, False) == []


def test_the_keys_stay_when_the_stack_left_parameters_of_its_own(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    secret(ssm, down_params.SECRETS[0])
    ssm.put_parameter(Name="/relay/config/table_name", Value="other-main", Type="String")
    with pytest.raises(CloudError, match="belong to another install in this account"):
        down_params.remove(ssm, False)
    assert down_params.SECRETS[0] in names(ssm)


def test_the_env_files_of_this_install_go_and_a_different_one_stays(tmp_path: Path) -> None:
    other = "RELAY_API_URL=https://other.example.test\nRELAY_CLI_CLIENT_ID=zzz\n"
    (tmp_path / "env").write_text(ENV)
    (tmp_path / "env.tag").write_text(ENV)
    (tmp_path / "env.tag.1").write_text(other)
    gone, left = envfile.remove(ENV, tmp_path, "tag")
    assert sorted(p.name for p in gone) == ["env", "env.tag"]
    assert [p.name for p in left] == ["env.tag.1"]
    (tmp_path / "env").write_text(other)
    gone, left = envfile.remove(ENV, tmp_path, "tag")
    assert gone == []
    assert sorted(p.name for p in left) == ["env", "env.tag.1"]
    gone, left = envfile.remove("", tmp_path, "tag")
    assert gone == []
    assert (tmp_path / "env").exists()


def test_emptying_can_leave_the_keys_it_is_told_to_and_pages_past_them(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    monkeypatch.setattr(emptying, "BATCH", 2)
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="state", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    s3.put_bucket_versioning(Bucket="state", VersioningConfiguration={"Status": "Enabled"})
    for key in (KEY, KEY, KEY, REMOVING_KEY, "a", "b", "c", "platform/terraform.tfstate"):
        s3.put_object(Bucket="state", Key=key, Body=b"x")
    emptying.empty(s3, "state", ACCOUNT, frozenset({KEY, REMOVING_KEY}))
    found = s3.list_object_versions(Bucket="state")["Versions"]
    assert sorted(v["Key"] for v in found) == [KEY, KEY, KEY, REMOVING_KEY]
    assert not is_empty(s3, "state", ACCOUNT)
    emptying.empty(s3, "state", ACCOUNT)
    assert is_empty(s3, "state", ACCOUNT)


def link(moto: Moto) -> Connection:
    return Connection("stand-in", "us-west-2", StandIn(moto.endpoint))


def test_the_check_names_what_is_left_and_says_nothing_of_what_is_gone(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ddb, ssm = moto.client("dynamodb"), moto.client("ssm")
    ddb.create_table(
        TableName="relay-main",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
    )
    secret(ssm, down_params.SECRETS[0])
    things = [
        ["aws_dynamodb_table", "relay-main"],
        ["aws_lambda_function", "relay-gone"],
        ["aws_s3_bucket", "relay-gone-bucket"],
        ["aws_iam_role", "relay-gone"],
        ["aws_instance", "i-0123456789abcdef0"],
        ["aws_cloudwatch_event_rule", "relay-gone-schedule"],
        ["aws_s3_bucket_policy", "relay-gone-bucket"],
    ]
    found = down_check.look(link(moto), ACCOUNT, "relay", things, False, sleep=lambda _: None)
    assert found.left == [
        "the parameter /relay/secrets/provider-api-key",
        "the table relay-main",
    ]
    assert found.kinds == 7
    ddb.delete_table(TableName="relay-main")
    ssm.delete_parameter(Name=down_params.SECRETS[0])
    assert down_check.look(link(moto), ACCOUNT, "relay", things, False).clean


def test_a_kept_key_does_not_count_as_left_and_one_that_was_not_asked_to_stay_does(
    world: tuple[Moto, Sandbox], github: FakeGitHub
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    stored_app(ssm, github)
    assert down_check.look(link(moto), ACCOUNT, "relay", [], True).clean
    found = down_check.look(link(moto), ACCOUNT, "relay", [], False)
    assert found.left == [f"the parameter {n}" for n in sorted(down_params.APP)]


def test_a_function_that_the_state_forgot_is_found_by_its_name(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    moto.client("iam").create_role(
        RoleName="relay-api",
        AssumeRolePolicyDocument='{"Version":"2012-10-17","Statement":[]}',
    )
    found = down_check.look(link(moto), ACCOUNT, "relay", [], False, sleep=lambda _: None)
    assert found.left == ["the IAM role relay-api"]


def test_a_denied_read_is_not_an_answer() -> None:
    def denied() -> bool:
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetFunction")

    with pytest.raises(CloudError, match="couldn't check what is left"):
        down_check.present(denied)

    def gone() -> bool:
        raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetFunction")

    assert down_check.present(gone) is False
