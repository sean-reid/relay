"""The end of `down` one part at a time, against the stand-in's AWS and a GitHub on loopback: the
App's key, the parameters outside the state, the env files, the check of what is left."""

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app_github import FakeGitHub
from botocore.exceptions import ClientError

from aws_sandbox import Sandbox
from relay_cloud import (
    down_app,
    down_check,
    down_params,
    down_stack,
    emptying,
    envfile,
    github_params,
    removal,
)
from relay_cloud.aws import Connection
from relay_cloud.down_rest import Target, describe_rest, finish, is_empty
from relay_cloud.errors import CloudError
from relay_cloud.github_calls import AppInfo, AppKey
from relay_cloud.github_host import GitHubHost
from relay_cloud.removal import Marker
from relay_cloud.settings import KEY, REMOVING_KEY, STATE_KEY
from relay_cloud.standin import StandIn, StoppedForTestError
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
    assert sorted(down_params.remove(ssm, True).gone) == sorted(down_params.SECRETS)
    assert names(ssm) == {*down_params.APP, "/relay/secrets/other"}
    assert down_params.remove(ssm, False).gone == list(down_params.APP)
    assert names(ssm) == {"/relay/secrets/other"}
    assert down_params.remove(ssm, False).gone == []


def test_the_keys_stay_when_the_stack_left_parameters_of_its_own(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    secret(ssm, down_params.SECRETS[0])
    ssm.put_parameter(Name="/relay/config/table_name", Value="other-main", Type="String")
    found = down_params.remove(ssm, False)
    assert found.gone == []
    assert found.foreign == ["/relay/config/table_name"]
    assert found.kept == [down_params.SECRETS[0]]
    assert down_params.SECRETS[0] in names(ssm)
    assert "did not make: /relay/config/table_name." in found.refusal()
    assert "If another relay install in this account uses them, leave them" in found.refusal()
    assert "I also kept these keys, which go with them: /relay/secrets/provider-api-key." in (
        found.refusal()
    )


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


class Cut:
    """An S3 client whose deletes fail after the first `allowed` objects."""

    def __init__(self, s3: Any, allowed: int) -> None:
        self.s3, self.allowed = s3, allowed

    def __getattr__(self, name: str) -> Any:
        return getattr(self.s3, name)

    def _spend(self) -> None:
        if self.allowed <= 0:
            raise ClientError({"Error": {"Code": "InternalError"}}, "DeleteObject")
        self.allowed -= 1

    def delete_object(self, **kwargs: Any) -> Any:
        self._spend()
        return self.s3.delete_object(**kwargs)

    def delete_objects(self, **kwargs: Any) -> Any:
        for item in kwargs["Delete"]["Objects"]:
            self._spend()
            self.s3.delete_object(
                Bucket=kwargs["Bucket"], Key=item["Key"], VersionId=item["VersionId"]
            )
        return {}


def written_states(moto: Moto, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(emptying, "BATCH", 2)
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="state", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    s3.put_bucket_versioning(Bucket="state", VersioningConfiguration={"Status": "Enabled"})
    for number in range(5):
        body = {"resources": [{"type": "aws_s3_bucket", "n": number}]}
        s3.put_object(Bucket="state", Key=STATE_KEY, Body=json.dumps(body).encode())
    s3.put_object(Bucket="state", Key=STATE_KEY, Body=json.dumps({"resources": []}).encode())
    return s3


def current_state(s3: Any) -> Any:
    try:
        return json.loads(s3.get_object(Bucket="state", Key=STATE_KEY)["Body"].read())
    except ClientError:
        return None


def test_emptying_newest_first_can_bring_an_old_state_back(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    s3 = written_states(moto, monkeypatch)
    with pytest.raises(CloudError):
        emptying.empty(Cut(s3, 1), "state", ACCOUNT)
    assert current_state(s3)["resources"] != []


@pytest.mark.parametrize("cut", range(7))
def test_the_state_goes_oldest_first_so_a_cut_leaves_the_empty_state_or_none(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch, cut: int
) -> None:
    moto, _ = world
    s3 = written_states(moto, monkeypatch)
    if cut < 6:
        with pytest.raises(CloudError):
            emptying.delete_versions_current_last(Cut(s3, cut), "state", ACCOUNT, STATE_KEY)
        assert current_state(s3) == {"resources": []}
    emptying.delete_versions_current_last(s3, "state", ACCOUNT, STATE_KEY)
    assert current_state(s3) is None
    assert s3.list_object_versions(Bucket="state").get("Versions") is None


def ended(moto: Moto, base: Path) -> tuple[Any, Target, removal.Held]:
    """A state bucket at the end of a removal: the empty state, the settings, other objects and
    a marker that is deleting."""
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="state", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    s3.put_bucket_versioning(Bucket="state", VersioningConfiguration={"Status": "Enabled"})
    for key in (STATE_KEY, KEY, "artifacts/a.zip", "platform/terraform.tfstate.tflock"):
        s3.put_object(Bucket="state", Key=key, Body=b'{"resources": []}')
    first = Marker(
        "2026-12-01T00:00:00+00:00", ACCOUNT, "us-west-2", "relay", [], step=1, token="t"
    )
    made = removal.create(s3, "state", ACCOUNT, first)
    assert made is not None
    held = removal.claim(s3, "state", ACCOUNT, made, "t", deleting=True)
    target = Target(link(moto), ACCOUNT, "relay", "state", base)
    return s3, target, held


def a_new_install(moto: Moto, target: Target) -> None:
    """What an `up` leaves once the bucket is free: its bucket and settings, a key, a folder."""
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="state", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    s3.put_object(Bucket="state", Key=KEY, Body=b"{}")
    moto.client("ssm").put_parameter(Name=down_params.SECRETS[0], Value="x", Type="SecureString")
    target.root.mkdir(parents=True)
    (target.root / "bootstrap").write_text("new")
    (target.base / "env").write_text(ENV)


def test_a_run_that_waited_through_another_end_and_an_up_deletes_nothing_of_the_new_install(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    moto, _ = world
    s3, target, held = ended(moto, tmp_path)
    assert finish(target, held, lambda step: None) is True
    with pytest.raises(ClientError):
        s3.head_bucket(Bucket="state")
    a_new_install(moto, target)
    with pytest.raises(CloudError, match="has gone on from here, so I stopped"):
        finish(target, held, lambda step: None)
    assert s3.get_object(Bucket="state", Key=KEY)["Body"].read() == b"{}"
    assert down_params.SECRETS[0] in names(moto.client("ssm"))
    assert (target.root / "bootstrap").read_text() == "new"
    assert (tmp_path / "env").read_text() == ENV


def test_two_runs_at_the_end_one_claim_wins_each_part(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    moto, _ = world
    s3, target, held = ended(moto, tmp_path)
    seen: list[str] = []

    def other(step: str) -> None:
        seen.append(step)
        if step == "parameters":
            now = removal.read_held(s3, "state", ACCOUNT)
            assert now is not None
            removal.claim(s3, "state", ACCOUNT, now, "b", deleting=True)

    with pytest.raises(CloudError, match="has gone on from here, so I stopped"):
        finish(target, held, other)
    assert seen == ["parameters"]
    assert s3.get_object(Bucket="state", Key=STATE_KEY)["Body"].read()


def test_an_up_that_starts_after_the_marker_is_gone_keeps_its_bucket(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    moto, _ = world
    s3, target, held = ended(moto, tmp_path)

    def up_begins(step: str) -> None:
        if step == "marker":
            s3.put_object(Bucket="state", Key=KEY, Body=b"{}")
            s3.put_object(Bucket="state", Key=STATE_KEY, Body=b'{"resources": [1]}')

    with pytest.raises(CloudError, match=r"is not empty. I left it and everything in it."):
        finish(target, held, up_begins)
    assert s3.head_bucket(Bucket="state")
    assert s3.get_object(Bucket="state", Key=KEY)["Body"].read() == b"{}"
    assert json.loads(s3.get_object(Bucket="state", Key=STATE_KEY)["Body"].read())["resources"]
    assert removal.read_held(s3, "state", ACCOUNT) is None


def test_the_end_says_where_the_app_is_before_the_marker_goes(
    world: tuple[Moto, Sandbox], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moto, _ = world
    s3, target, held = ended(moto, tmp_path)
    marker = replace(held.marker, app_url="https://example.test/apps/x", app_name="x")
    held = removal.write(s3, "state", ACCOUNT, held, marker)
    shown: list[str] = []

    def stop(step: str) -> None:
        if step == "local":
            shown.append(capsys.readouterr().out)
        if step == "state":
            shown.append(capsys.readouterr().out)
            raise StoppedForTestError(step)

    with pytest.raises(StoppedForTestError):
        finish(target, held, stop)
    assert "open https://example.test/apps/x" in "".join(shown)
    assert removal.read_held(s3, "state", ACCOUNT) is not None


def test_what_a_rerun_finds_without_a_marker_is_told_plainly(tmp_path: Path) -> None:
    target = Target(Connection(None, "us-west-2", None), ACCOUNT, "relay", "state", tmp_path)
    assert "is empty and has no removal marker" in describe_rest(target, bucket_exists=True)
    assert "does not empty anything" in describe_rest(target, bucket_exists=True)
    assert "the folder" in describe_rest(target, bucket_exists=False)


class Ties:
    """An S3 client that lists every version with the same timestamp and the oldest listed
    first, as a bucket does for versions written in one second."""

    def __init__(self, s3: Any) -> None:
        self.s3 = s3

    def __getattr__(self, name: str) -> Any:
        return getattr(self.s3, name)

    def list_object_versions(self, **kwargs: Any) -> Any:
        page = self.s3.list_object_versions(**kwargs)
        stamp = datetime(2026, 12, 8, tzinfo=UTC)
        for kind in ("Versions", "DeleteMarkers"):
            page[kind] = [{**v, "LastModified": stamp} for v in reversed(page.get(kind, []))]
        return page


@pytest.mark.parametrize("cut", range(8))
def test_the_current_state_goes_last_whatever_the_timestamps_and_pages(
    world: tuple[Moto, Sandbox], monkeypatch: pytest.MonkeyPatch, cut: int
) -> None:
    moto, _ = world
    s3 = written_states(moto, monkeypatch)
    s3.put_object(Bucket="state", Key=STATE_KEY, Body=json.dumps({"resources": []}).encode())
    s3.delete_object(Bucket="state", Key=STATE_KEY)
    s3.put_object(Bucket="state", Key=STATE_KEY, Body=json.dumps({"resources": []}).encode())
    total = len(s3.list_object_versions(Bucket="state", Prefix=STATE_KEY)["Versions"]) + 1
    if cut < total:
        with pytest.raises(CloudError):
            emptying.delete_versions_current_last(Cut(Ties(s3), cut), "state", ACCOUNT, STATE_KEY)
        assert current_state(s3) == {"resources": []}
    emptying.delete_versions_current_last(Ties(s3), "state", ACCOUNT, STATE_KEY)
    assert current_state(s3) is None


def test_parameters_the_stack_left_end_the_run_with_what_is_the_installs_done_and_a_rerun_finishes(
    world: tuple[Moto, Sandbox], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moto, _ = world
    s3, target, held = ended(moto, tmp_path)
    ssm = moto.client("ssm")
    secret(ssm, down_params.SECRETS[0])
    ssm.put_parameter(Name="/relay/config/table_name", Value="relay-main", Type="String")
    target.root.mkdir(parents=True)
    (target.root / "bootstrap").write_text("x")

    assert finish(target, held, lambda step: None) is False
    shown = capsys.readouterr().out
    assert "If nothing uses them, delete them in Parameter Store" in shown
    assert "I also kept these keys, which go with them: /relay/secrets/provider-api-key." in shown
    assert not target.root.exists()
    assert names(ssm) == {"/relay/config/table_name", down_params.SECRETS[0]}
    assert removal.read_held(s3, "state", ACCOUNT) is not None
    assert s3.head_bucket(Bucket="state")

    ssm.delete_parameter(Name="/relay/config/table_name")
    again = removal.read_held(s3, "state", ACCOUNT)
    assert again is not None
    assert finish(target, again, lambda step: None) is True
    assert names(ssm) == set()
    with pytest.raises(ClientError):
        s3.head_bucket(Bucket="state")


def named(kind: str, value: str) -> list[dict[str, Any]]:
    return [{"ResourceType": kind, "Tags": [{"Key": "Name", "Value": value}]}]


def test_what_of_the_block_is_in_the_account_is_found_by_its_tags_and_its_bucket_names(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    ec2, s3 = moto.client("ec2"), moto.client("s3")
    place = {"LocationConstraint": "us-west-2"}
    assert down_stack.in_aws(link(moto), "relay") == []
    ec2.run_instances(
        ImageId="ami-12345678",
        MinCount=1,
        MaxCount=1,
        TagSpecifications=named("instance", "other-worker"),
    )
    s3.create_bucket(Bucket="relay-reports-0123abcd", CreateBucketConfiguration=place)
    s3.create_bucket(Bucket="relay-notes-0123abcd", CreateBucketConfiguration=place)
    assert down_stack.in_aws(link(moto), "relay") == ["the bucket relay-reports-0123abcd"]
    made = ec2.run_instances(
        ImageId="ami-12345678",
        MinCount=1,
        MaxCount=1,
        TagSpecifications=named("instance", "relay-worker"),
    )["Instances"][0]["InstanceId"]
    volume = ec2.create_volume(
        AvailabilityZone="us-west-2a",
        Size=1,
        TagSpecifications=named("volume", "relay-worker-data"),
    )["VolumeId"]
    vpc = ec2.create_vpc(CidrBlock="10.9.0.0/16", TagSpecifications=named("vpc", "relay-worker"))[
        "Vpc"
    ]["VpcId"]
    assert down_stack.in_aws(link(moto), "relay") == [
        f"the worker machine {made}",
        f"the data volume {volume}",
        f"the network {vpc}",
        "the bucket relay-reports-0123abcd",
    ]
    assert not down_stack.nothing_in_aws(link(moto), "relay")
    ec2.terminate_instances(InstanceIds=[made])
    assert f"the worker machine {made}" not in down_stack.in_aws(link(moto), "relay")
