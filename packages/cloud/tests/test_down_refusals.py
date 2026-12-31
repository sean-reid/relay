"""Everything `down` refuses, with the install it was run against left exactly as it was.

An install made by hand can exist in another account with the same names, and a second install in
this account can share its parameters. Each case here gives `down` the account number, so the only
thing that can stop it is its own proof that the install is the one `up` made, and each ends by
saying that no call that writes reached the stand-in and that the schedule, the worker and both
protections are as they were."""

import json
from collections.abc import Iterator

import pytest
from an_install import ARGS, READ_ARGS, STATE_BUCKET, Installed, install

from aws_sandbox import REGION
from relay_cloud import down_params, settings
from stand_in_world import ACCOUNT, Moto, Result, Terminal, run_without_terminal

pytestmark = pytest.mark.tofu

OTHER = "210987654321"
CONFIRM = ["--confirm-account", ACCOUNT]


@pytest.fixture(scope="module")
def installed(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    return install(stand_in_server, tmp_path_factory.mktemp("refusals"))


@pytest.fixture(autouse=True)
def _intact(installed: Installed) -> Iterator[None]:
    installed.moto.beats = False
    installed.intact()
    yield
    installed.intact()


def down(installed: Installed, *args: str, confirm: bool = True) -> Result:
    installed.moto.forget_calls()
    return run_without_terminal(
        installed.sandbox,
        [*(args or READ_ARGS), *(CONFIRM if confirm else [])],
        command="down",
    )


def written(installed: Installed) -> list[dict[str, str]]:
    """The writes that reached the stand-in, apart from OpenTofu taking and giving back its lock."""
    return [c for c in installed.moto.writes() if not c["path"].endswith(".tflock")]


def refused(installed: Installed, message: str, *args: str, locks: bool = False) -> Result:
    done = down(installed, *args)
    assert done.code == 1, done.output
    assert message in done.output, done.output
    assert "I changed nothing" in done.output
    assert "Remove relay from AWS account" not in done.output
    assert written(installed) == []
    if not locks:
        assert installed.moto.writes() == []
    return done


def test_another_prefix_finds_nothing_to_remove(installed: Installed) -> None:
    refused(installed, "there is no state bucket", *READ_ARGS, "--name-prefix", "other")


def test_another_region_finds_nothing_to_remove(installed: Installed) -> None:
    refused(installed, "there is no state bucket", "--profile", "stand-in", "--region", "us-east-1")


def test_a_profile_for_another_account_finds_nothing_and_a_squatted_name_is_refused(
    installed: Installed,
) -> None:
    from relay_cloud import bucket

    squat = bucket.name_for(OTHER, REGION, "relay")
    with installed.in_account(OTHER):
        refused(installed, f"account {OTHER}")
        installed.moto.client("s3").create_bucket(
            Bucket=squat, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        try:
            refused(installed, f"The state bucket name {squat} is taken")
        finally:
            installed.moto.client("s3").delete_bucket(Bucket=squat)


def test_a_state_bucket_of_the_right_name_in_another_region_is_refused(
    installed: Installed,
) -> None:
    name = installed.make_state_bucket("alt", "us-east-1")
    try:
        refused(installed, f"the bucket {name} is in us-east-1", *READ_ARGS, "--name-prefix", "alt")
    finally:
        installed.moto.client("s3").delete_bucket(Bucket=name)


def test_settings_that_say_another_program_made_it_are_refused(installed: Installed) -> None:
    with installed.altered(settings.KEY, '"created_by": "relay-cloud"', '"created_by": "other"'):
        refused(installed, "say other")


def test_settings_for_another_prefix_are_refused(installed: Installed) -> None:
    with installed.altered(settings.KEY, '"name_prefix": "relay"', '"name_prefix": "other"'):
        refused(installed, "prefix other")


def test_a_state_file_copied_from_another_account_is_refused(installed: Installed) -> None:
    with installed.altered(settings.STATE_KEY, ACCOUNT, OTHER):
        refused(installed, f"was made in {OTHER}")


def test_a_state_that_names_both_accounts_is_refused(installed: Installed) -> None:
    with installed.altered(
        settings.STATE_KEY, f'"account_id":"{ACCOUNT}"', f'"account_id":"{OTHER}"'
    ):
        refused(installed, f"{ACCOUNT}, {OTHER}")


def test_a_state_file_copied_from_another_region_is_refused(installed: Installed) -> None:
    with installed.altered(settings.STATE_KEY, f":{REGION}:", ":eu-west-1:"):
        refused(installed, "copied from another region")


def test_a_state_file_made_for_another_prefix_is_refused(installed: Installed) -> None:
    with installed.altered(settings.STATE_KEY, "relay-main", "other-main"):
        refused(installed, "not named for the prefix relay")


def test_a_second_prefix_whose_bucket_holds_this_installs_state_is_refused(
    installed: Installed,
) -> None:
    """Another install in this account, with its own bucket and settings, that was given a copy of
    this install's state: its names are not its own prefix's."""
    name = installed.make_state_bucket("other")
    s3 = installed.moto.client("s3")
    stored = json.loads(
        s3.get_object(Bucket=STATE_BUCKET, Key=settings.KEY)["Body"].read().decode()
    )
    s3.put_object(
        Bucket=name,
        Key=settings.KEY,
        Body=json.dumps({**stored, "name_prefix": "other"}).encode(),
    )
    s3.put_object(Bucket=name, Key=settings.STATE_KEY, Body=json.dumps(installed.state()).encode())
    try:
        refused(installed, "not named for the prefix other", *READ_ARGS, "--name-prefix", "other")
    finally:
        for version in s3.list_object_versions(Bucket=name).get("Versions", []):
            s3.delete_object(Bucket=name, Key=version["Key"], VersionId=version["VersionId"])
        s3.delete_bucket(Bucket=name)


def test_a_thing_with_the_right_name_that_the_state_does_not_record_is_refused(
    installed: Installed,
) -> None:
    pools = installed.moto.client("cognito-idp")
    made = pools.create_user_pool(PoolName="relay-owner")["UserPool"]["Id"]
    try:
        refused(installed, f"the user pool relay-owner ({made}) is in account")
    finally:
        pools.delete_user_pool(UserPoolId=made)


def test_parameters_that_another_install_wrote_are_not_this_installs_to_remove(
    installed: Installed,
) -> None:
    ssm = installed.moto.client("ssm")
    name = "/relay/config/table_name"
    real = ssm.get_parameter(Name=name)["Parameter"]["Value"]
    ssm.put_parameter(Name=name, Value="other-main", Type="String", Overwrite=True)
    try:
        refused(installed, f"{name} says other-main")
    finally:
        ssm.put_parameter(Name=name, Value=real, Type="String", Overwrite=True)


def test_a_removal_marker_for_another_install_stops_it(installed: Installed) -> None:
    s3 = installed.moto.client("s3")
    other = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "account": ACCOUNT,
        "region": REGION,
        "name_prefix": "other",
        "things": [],
        "format": 1,
    }
    s3.put_object(Bucket=STATE_BUCKET, Key=settings.REMOVING_KEY, Body=json.dumps(other).encode())
    installed.moto.forget_calls()
    try:
        done = run_without_terminal(installed.sandbox, [*READ_ARGS, *CONFIRM], command="down")
        assert written(installed) == []
    finally:
        installed.drop_marker()
    assert done.code == 1, done.output
    assert "was written for another install" in done.output
    installed.intact()


def test_a_state_holding_an_account_wide_provider_is_refused_before_anything_changes(
    installed: Installed,
) -> None:
    iam = installed.moto.client("iam")
    arn = iam.create_open_id_connect_provider(
        Url="https://token.example.com",
        ClientIDList=["sts.amazonaws.com"],
        ThumbprintList=["a" * 40],
    )["OpenIDConnectProviderArn"]
    shared = {
        "mode": "managed",
        "type": "aws_iam_openid_connect_provider",
        "name": "github",
        "provider": 'provider["registry.opentofu.org/hashicorp/aws"]',
        "instances": [
            {
                "schema_version": 0,
                "attributes": {
                    "arn": arn,
                    "client_id_list": ["sts.amazonaws.com"],
                    "id": arn,
                    "tags": None,
                    "tags_all": {},
                    "thumbprint_list": ["a" * 40],
                    "url": "token.example.com",
                },
                "sensitive_attributes": [],
            }
        ],
    }
    try:
        with installed.altered(
            settings.STATE_KEY, '"resources":[', f'"resources":[{json.dumps(shared)},', once=True
        ):
            done = refused(installed, "which this checkout's infra does not declare", locks=True)
            assert "aws_iam_openid_connect_provider.github" in done.output
        assert iam.list_open_id_connect_providers()["OpenIDConnectProviderList"]
    finally:
        iam.delete_open_id_connect_provider(OpenIDConnectProviderArn=arn)


def test_a_number_that_is_not_the_account_changes_nothing(installed: Installed) -> None:
    done = down(installed, *READ_ARGS, "--confirm-account", "210987654321", confirm=False)
    assert done.code == 1, done.output
    assert "Remove relay from AWS account 123456789012 (us-west-2)" in done.output
    assert "That wasn't the account number, so I changed nothing." in done.output
    assert written(installed) == []


def test_a_wrong_number_typed_at_a_terminal_changes_nothing(installed: Installed) -> None:
    installed.moto.forget_calls()
    terminal = Terminal(installed.sandbox, READ_ARGS, command="down")
    terminal.wait_for(f"Type the account number {ACCOUNT} to go ahead")
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 1, done.output
    assert "That wasn't the account number, so I changed nothing." in done.output
    assert written(installed) == []


def test_without_a_terminal_or_the_number_it_shows_the_screen_and_asks_for_the_flag(
    installed: Installed,
) -> None:
    done = down(installed, *READ_ARGS, confirm=False)
    assert done.code == 1, done.output
    assert "Remove relay from AWS account 123456789012" in done.output
    assert "There is no terminal to answer in. Pass --confirm-account" in done.output
    assert written(installed) == []


def test_a_lock_left_by_a_killed_run_stops_it_before_anything_changes_and_names_the_way_out(
    installed: Installed,
) -> None:
    key = f"{settings.STATE_KEY}.tflock"
    lock = {
        "ID": "11111111-2222-3333-4444-555555555555",
        "Operation": "OperationTypeApply",
        "Info": "",
        "Who": "another-run",
        "Version": "1.13.0",
        "Created": "2026-12-07T10:00:00Z",
        "Path": f"{STATE_BUCKET}/{settings.STATE_KEY}",
    }
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=json.dumps(lock).encode())
    try:
        done = down(installed)
        assert done.code == 1, done.output
        assert "Another run holds the state lock while I was planning the removal" in done.output
        assert "force-unlock 11111111-2222-3333-4444-555555555555" in done.output
        assert written(installed) == []
        assert s3.head_object(Bucket=STATE_BUCKET, Key=key)
    finally:
        for found in s3.list_object_versions(Bucket=STATE_BUCKET, Prefix=key).get("Versions", []):
            s3.delete_object(Bucket=STATE_BUCKET, Key=key, VersionId=found["VersionId"])


def extra(kind: str, resource: str, **attributes: object) -> str:
    """A resource that someone added to the state, as the state text holds one."""
    return json.dumps(
        {
            "mode": "managed",
            "type": kind,
            "name": resource,
            "provider": 'provider["registry.opentofu.org/hashicorp/aws"]',
            "instances": [
                {"schema_version": 0, "attributes": attributes, "sensitive_attributes": []}
            ],
        }
    )


@pytest.mark.parametrize(
    ("added", "said"),
    [
        (extra("aws_s3_bucket", "extra", id="mine-bucket"), "aws_s3_bucket.extra"),
        (
            extra("aws_dynamodb_table", "second", id="mine", name="mine"),
            "aws_dynamodb_table.second",
        ),
        (extra("aws_vpc", "mine", id="vpc-0123456789abcdef0"), "aws_vpc.mine"),
        (extra("aws_sns_topic", "mine", id="mine", name="mine"), "aws_sns_topic.mine"),
        (
            extra("aws_sns_topic", "second", id="x", name="relay-owner"),
            "which this checkout's infra does not declare",
        ),
    ],
)
def test_something_added_to_the_state_is_named_and_nothing_is_deleted(
    installed: Installed, added: str, said: str
) -> None:
    with installed.altered(
        settings.STATE_KEY, '"resources":[', f'"resources":[{added},', once=True
    ):
        done = refused(installed, said)
    assert "I changed nothing" in done.output


def test_a_bucket_imported_at_a_declared_address_is_refused_by_its_name(
    installed: Installed,
) -> None:
    inputs = next(r.id for r in installed.inventory().of("aws_s3_bucket") if r.index == "inputs")
    with installed.altered(settings.STATE_KEY, inputs, "someone-elses-bucket"):
        refused(installed, 'aws_s3_bucket.data["inputs"] as someone-elses-bucket')


def test_a_marker_that_does_not_list_what_the_state_records_stops_the_run(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    marker = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "account": ACCOUNT,
        "region": REGION,
        "name_prefix": "relay",
        "things": [["aws_dynamodb_table", "relay-main"]],
        "format": 1,
    }
    s3.put_object(Bucket=STATE_BUCKET, Key=settings.REMOVING_KEY, Body=json.dumps(marker).encode())
    try:
        installed.moto.forget_calls()
        done = run_without_terminal(installed.sandbox, [*READ_ARGS, *CONFIRM], command="down")
        assert written(installed) == []
    finally:
        installed.drop_marker()
    assert done.code == 1, done.output
    assert "which was not there when this removal began on 2026-12-01" in done.output


def test_up_refuses_while_a_removal_is_half_done_and_gives_the_command(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key=settings.REMOVING_KEY, Body=b"{}")
    try:
        installed.moto.forget_calls()
        done = run_without_terminal(installed.sandbox, ARGS, command="up")
        assert written(installed) == []
    finally:
        installed.drop_marker()
    assert done.code == 1, done.output
    assert "A removal of this install is half done in account 123456789012" in done.output
    assert "Run `uv run relay cloud down` to finish it" in done.output
    assert "I changed nothing" in done.output


def test_a_profile_that_changes_after_the_number_is_typed_changes_nothing(
    installed: Installed,
) -> None:
    installed.moto.forget_calls()
    terminal = Terminal(installed.sandbox, READ_ARGS, command="down")
    terminal.wait_for(f"Type the account number {ACCOUNT} to go ahead")
    with installed.in_account(OTHER):
        installed.moto.forget_calls()
        terminal.send(ACCOUNT)
        done = terminal.finish()
        assert written(installed) == []
    assert done.code == 1, done.output
    assert f"The profile now answers as account {OTHER}" in done.output
    assert "I changed nothing." in done.output


def test_an_install_that_changes_while_the_screen_is_read_is_not_removed(
    installed: Installed,
) -> None:
    serial = installed.state()["serial"]
    installed.moto.forget_calls()
    terminal = Terminal(installed.sandbox, READ_ARGS, command="down")
    terminal.wait_for(f"Type the account number {ACCOUNT} to go ahead")
    with installed.altered(
        settings.STATE_KEY, f'"serial":{serial},', f'"serial":{serial + 1},', once=True
    ):
        installed.moto.forget_calls()
        terminal.send(ACCOUNT)
        done = terminal.finish()
        assert written(installed) == []
    assert done.code == 1, done.output
    assert (
        "The install changed while you were reading. I changed nothing. Run me again."
        in done.output
    )


def test_a_removal_with_an_empty_state_leaves_the_keys_of_another_install_alone(
    installed: Installed,
) -> None:
    """The platform is gone from the state, but the account still holds another install's
    parameters under /relay/config/, so the keys under /relay/secrets/ may be its."""
    s3 = installed.moto.client("s3")
    name = installed.make_state_bucket("gone")
    stored = json.loads(s3.get_object(Bucket=STATE_BUCKET, Key=settings.KEY)["Body"].read())
    s3.put_object(
        Bucket=name, Key=settings.KEY, Body=json.dumps({**stored, "name_prefix": "gone"}).encode()
    )
    emptied: dict[str, object] = installed.state() | {"resources": [], "outputs": {}}
    s3.put_object(Bucket=name, Key=settings.STATE_KEY, Body=json.dumps(emptied).encode())
    marker = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "account": ACCOUNT,
        "region": REGION,
        "name_prefix": "gone",
        "things": [["aws_dynamodb_table", "gone-main"]],
        "format": 1,
        "deleting_since": "2026-12-01T00:05:00+00:00",
    }
    s3.put_object(Bucket=name, Key=settings.REMOVING_KEY, Body=json.dumps(marker).encode())
    try:
        installed.moto.forget_calls()
        done = run_without_terminal(
            installed.sandbox, [*READ_ARGS, *CONFIRM, "--name-prefix", "gone"], command="down"
        )
        written = [(c["method"], c["path"].rsplit("/", 1)[-1]) for c in installed.moto.writes()]
        taken = settings.removal_started(s3, name, ACCOUNT)
    finally:
        for found in s3.list_object_versions(Bucket=name).get("Versions", []):
            s3.delete_object(Bucket=name, Key=found["Key"], VersionId=found["VersionId"])
        for found in s3.list_object_versions(Bucket=name).get("DeleteMarkers", []):
            s3.delete_object(Bucket=name, Key=found["Key"], VersionId=found["VersionId"])
        s3.delete_bucket(Bucket=name)
    assert done.code == 1, done.output
    assert "that this removal did not make: " in done.output
    assert set(written) == {("PUT", "removing.json")}
    assert taken
    assert set(down_params.names(installed.moto.client("ssm"))) >= {
        "/relay/config/table_name",
        "/relay/secrets/provider-api-key",
    }


def test_up_and_status_name_the_cancel_only_while_nothing_has_been_deleted(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    marker = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "account": ACCOUNT,
        "region": REGION,
        "name_prefix": "relay",
        "things": [],
        "format": 1,
        "deleting_since": "",
    }
    cancel = "`uv run relay cloud down --cancel`"
    try:
        s3.put_object(
            Bucket=STATE_BUCKET, Key=settings.REMOVING_KEY, Body=json.dumps(marker).encode()
        )
        up = run_without_terminal(installed.sandbox, ARGS, command="up")
        status = run_without_terminal(installed.sandbox, READ_ARGS, command="status")
        assert cancel in up.output
        assert cancel in status.output
        s3.put_object(
            Bucket=STATE_BUCKET,
            Key=settings.REMOVING_KEY,
            Body=json.dumps({**marker, "deleting_since": "2026-12-01T00:05:00+00:00"}).encode(),
        )
        up = run_without_terminal(installed.sandbox, ARGS, command="up")
        status = run_without_terminal(installed.sandbox, READ_ARGS, command="status")
    finally:
        installed.drop_marker()
    assert cancel not in up.output
    assert cancel not in status.output
    assert "Run `uv run relay cloud down` to finish it." in up.output
    assert "Run `uv run relay cloud down` to finish it." in status.output


def test_a_cancelled_marker_is_said_by_status_and_cancel_and_down_starts_over_only_after_the_number(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    marker = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "account": ACCOUNT,
        "region": REGION,
        "name_prefix": "relay",
        "things": [],
        "format": 1,
        "cancelled_at": "2026-12-01T00:10:00+00:00",
    }
    s3.put_object(Bucket=STATE_BUCKET, Key=settings.REMOVING_KEY, Body=json.dumps(marker).encode())
    try:
        status = run_without_terminal(installed.sandbox, READ_ARGS, command="status")
        assert status.code == 3, status.output
        assert status.output.strip() == (
            "A removal of this install was cancelled on 2026-12-01. Run `uv run relay cloud up` "
            "to put back what it turned off."
        )
        installed.moto.forget_calls()
        again = run_without_terminal(
            installed.sandbox, [*READ_ARGS, *CONFIRM, "--cancel"], command="down"
        )
        assert again.code == 0, again.output
        assert "The removal is already cancelled. Nothing was deleted." in again.output
        assert installed.moto.writes() == []
        wrong = run_without_terminal(
            installed.sandbox, [*READ_ARGS, "--confirm-account", "210987654321"], command="down"
        )
        assert wrong.code == 1, wrong.output
        assert (
            "A removal of this install was cancelled on 2026-12-01. This run starts a new one."
            in (wrong.output)
        )
        assert "That wasn't the account number, so I changed nothing." in wrong.output
        assert installed.marker() is not None
        assert installed.marker().cancelled_at  # type: ignore[union-attr]
    finally:
        installed.drop_marker()
    installed.intact()
