import os
import stat
from pathlib import Path

import pytest

from relay_cloud import envfile, existing, identity, plans, prompts, screen, tools
from relay_cloud.aws import Connection, refuse_endpoint_variables
from relay_cloud.errors import CloudError
from relay_cloud.layout import Layout
from relay_cloud.settings import Settings
from relay_cloud.standin import StandIn

PLAN = {
    "resource_changes": [
        {
            "address": "aws_sns_topic.owner",
            "type": "aws_sns_topic",
            "mode": "managed",
            "change": {"actions": ["create"]},
        },
        {
            "address": "aws_s3_bucket.dashboard",
            "type": "aws_s3_bucket",
            "mode": "managed",
            "change": {"actions": ["update"]},
        },
        {
            "address": "aws_dynamodb_table.main",
            "type": "aws_dynamodb_table",
            "mode": "managed",
            "change": {"actions": ["no-op"]},
        },
        {
            "address": "data.aws_caller_identity.routing",
            "type": "aws_caller_identity",
            "mode": "data",
            "change": {"actions": ["read"]},
        },
    ]
}


def test_a_plan_keeps_creates_and_updates_and_drops_the_rest() -> None:
    plan = plans.summarize(PLAN)
    assert plan.of("create") == ["aws_sns_topic.owner"]
    assert plan.of("update") == ["aws_s3_bucket.dashboard"]
    assert plan.unsafe == []
    plans.refuse_removals(plan)


@pytest.mark.parametrize("actions", [["delete", "create"], ["create", "delete"], ["delete"]])
def test_a_plan_that_deletes_or_replaces_is_refused(actions: list[str]) -> None:
    shown = {
        "resource_changes": [
            {
                "address": "aws_sns_topic_subscription.owner_email",
                "type": "aws_sns_topic_subscription",
                "mode": "managed",
                "change": {"actions": actions},
            }
        ]
    }
    with pytest.raises(CloudError, match=r"delete or replace 1 resource.*owner_email"):
        plans.refuse_removals(plans.summarize(shown))


def test_the_applied_plan_must_be_the_previewed_one() -> None:
    previewed = plans.summarize(PLAN)
    extra = {
        "resource_changes": [
            *PLAN["resource_changes"],
            {
                "address": "aws_sns_topic.other",
                "type": "aws_sns_topic",
                "mode": "managed",
                "change": {"actions": ["create"]},
            },
        ]
    }
    plans.require_same(previewed, plans.summarize(PLAN))
    with pytest.raises(CloudError, match="not the one you said yes to"):
        plans.require_same(previewed, plans.summarize(extra))


TARGET = ("123456789012", "us-west-2", "relay")


def made_here(prefix: str = "relay") -> Settings:
    return Settings("123456789012", "us-west-2", prefix, "owner@example.com", "5")


def test_nothing_found_needs_no_proof() -> None:
    existing.refuse_if_not_ours(existing.Found(), None, None, TARGET)


def test_something_found_with_no_settings_of_ours_is_refused() -> None:
    found = existing.Found(function="relay-api", table="relay-main")
    with pytest.raises(
        CloudError, match="didn't make: the function relay-api, the table relay-main"
    ):
        existing.refuse_if_not_ours(found, None, None, TARGET)


def test_settings_for_another_prefix_or_account_are_not_proof() -> None:
    found = existing.Found(function="relay-api")
    with pytest.raises(CloudError):
        existing.refuse_if_not_ours(found, made_here("other"), None, TARGET)


def test_our_settings_cover_a_half_made_install_with_no_state_yet() -> None:
    existing.refuse_if_not_ours(existing.Found(function="relay-api"), made_here(), None, TARGET)


def test_our_settings_do_not_cover_what_our_state_does_not_name() -> None:
    state = '{"resources": [{"name": "relay-api"}]}'
    existing.refuse_if_not_ours(existing.Found(function="relay-api"), made_here(), state, TARGET)
    with pytest.raises(CloudError, match="/relay/config/x"):
        existing.refuse_if_not_ours(
            existing.Found(function="relay-api", parameters=["/relay/config/x"]),
            made_here(),
            state,
            TARGET,
        )


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.0.0.1:5000",
        "http://192.168.0.5:5000",
        "http://localhost:5000",
        "http://127.0.0.1",
        "http://s3.amazonaws.com:80",
        "http://127.0.0.1.example.com:80",
    ],
)
def test_a_stand_in_must_be_a_loopback_address(endpoint: str) -> None:
    with pytest.raises(CloudError, match="stand-in must be"):
        StandIn(endpoint)


def test_an_endpoint_variable_is_refused() -> None:
    with pytest.raises(CloudError, match="AWS_ENDPOINT_URL_S3 is set"):
        refuse_endpoint_variables({"PATH": "/bin", "AWS_ENDPOINT_URL_S3": "http://127.0.0.1:1"})
    refuse_endpoint_variables({"PATH": "/bin"})


def test_children_get_the_pinned_profile_and_region_and_no_other_credentials() -> None:
    environ = {
        "PATH": "/bin",
        "AWS_PROFILE": "other",
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
        "AWS_SESSION_TOKEN": "x",
        "TF_VAR_owner_email": "x@example.com",
        "TF_CLI_ARGS_plan": "-destroy",
        "TF_WORKSPACE": "w",
    }
    env = Connection("work", "eu-west-1").tofu_env(environ)
    assert env["AWS_PROFILE"] == "work"
    assert env["AWS_REGION"] == env["AWS_DEFAULT_REGION"] == "eu-west-1"
    assert env["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] == "true"
    assert not {
        "AWS_ACCESS_KEY_ID",
        "AWS_SESSION_TOKEN",
        "TF_VAR_owner_email",
        "TF_WORKSPACE",
    } & set(env)
    assert not [name for name in env if name.startswith("TF_CLI_ARGS")]


def test_the_dashboard_script_never_sees_the_general_endpoint_variable() -> None:
    connection = Connection("p", "us-west-2", StandIn("http://127.0.0.1:4566"))
    assert not [n for n in connection.dashboard_env({}) if n.startswith("AWS_ENDPOINT_URL")]
    assert connection.tofu_env({})["AWS_ENDPOINT_URL"] == "http://127.0.0.1:4566"


def test_the_layout_is_private_and_leaves_programs_alone(tmp_path: Path) -> None:
    layout = Layout.for_target(tmp_path / ".relay", "123456789012", "us-west-2")
    layout.create()
    inner = layout.directory("platform")
    plain, program = inner / "state", inner / "tofu-provider"
    plain.write_text("x")
    program.write_text("x")
    plain.chmod(0o644)
    program.chmod(0o755)
    (inner / "link").symlink_to(program)
    layout.harden()
    assert stat.S_IMODE(layout.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(inner.stat().st_mode) == 0o700
    assert stat.S_IMODE(plain.stat().st_mode) == 0o600
    assert stat.S_IMODE(program.stat().st_mode) == 0o755


def test_without_a_terminal_a_missing_answer_and_the_yes_both_stop_the_command() -> None:
    with pytest.raises(CloudError, match="I need --email"):
        prompts.ask("Email", "--email", prompts.EMAIL, "an email", given=None)
    with pytest.raises(CloudError, match="no terminal to type yes in"):
        prompts.confirm()


def test_a_flag_that_is_not_valid_is_named() -> None:
    with pytest.raises(CloudError, match="--email 'nope' is not valid"):
        prompts.ask("Email", "--email", prompts.EMAIL, "an email address", given="nope")


def test_a_missing_program_comes_with_its_install_line() -> None:
    with pytest.raises(CloudError, match=r"tofu: brew install opentofu"):
        tools.require({"PATH": "/nonexistent"})


def test_the_screen_lists_groups_without_inventing_prices() -> None:
    plan = plans.summarize(
        {
            "resource_changes": [
                {
                    "address": "aws_lambda_function.api",
                    "type": "aws_lambda_function",
                    "mode": "managed",
                    "change": {"actions": ["create"]},
                },
                {
                    "address": "aws_s3_bucket.dashboard",
                    "type": "aws_s3_bucket",
                    "mode": "managed",
                    "change": {"actions": ["create"]},
                },
                {
                    "address": 'aws_s3_bucket.data["inputs"]',
                    "type": "aws_s3_bucket",
                    "mode": "managed",
                    "change": {"actions": ["create"]},
                },
            ]
        }
    )
    text = screen.render(
        screen.Facts(
            account="123456789012",
            region="eu-west-1",
            profile="work",
            caller="arn:aws:iam::123456789012:user/me",
            prefix="relay",
            email="owner@example.com",
            month_limit="5",
            state_bucket="relay-tfstate-x",
            bucket_plan=None,
            plan=plan,
            dashboard_files=12,
            user_missing=True,
        )
    )
    assert "Dashboard: a CloudFront site and the bucket behind it (1 resources)" in text
    assert "Data: " in text
    assert "API: " in text
    assert "nothing in this plan bills by the hour" in text
    assert "no confirmed prices" in text
    assert "$" not in text.split("Month limit")[0]
    assert "Month limit on model spend: $5" in text
    assert "Nothing has been changed so far." in text


def test_an_env_file_that_is_not_there_is_written_private(tmp_path: Path) -> None:
    text = "RELAY_API_URL=https://api.example.com\n"
    path, outcome = envfile.save(text, tmp_path / ".relay", "relay")
    assert (path, outcome) == (tmp_path / ".relay" / "env", envfile.WRITTEN)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert envfile.save(text, tmp_path / ".relay", "relay")[1] == envfile.CURRENT


def test_a_different_env_file_is_left_alone_and_the_new_one_goes_beside_it(tmp_path: Path) -> None:
    base = tmp_path / ".relay"
    base.mkdir()
    mine = base / "env"
    mine.write_text("RELAY_API_URL=https://other.example.com\n")
    before = mine.read_bytes()
    path, outcome = envfile.save("RELAY_API_URL=https://api.example.com\n", base, "relay")
    assert (path, outcome) == (base / "env.relay", envfile.BESIDE)
    assert mine.read_bytes() == before
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_an_env_file_that_does_not_parse_is_also_left_alone(tmp_path: Path) -> None:
    base = tmp_path / ".relay"
    base.mkdir()
    (base / "env").write_text("this is not an env file\n")
    _, outcome = envfile.save("RELAY_API_URL=https://api.example.com\n", base, "relay")
    assert outcome == envfile.BESIDE
    assert (base / "env").read_text() == "this is not an env file\n"


def _fake(arn: str) -> object:
    class Sts:
        def get_caller_identity(self) -> dict[str, str]:
            return {"Account": "123456789012", "Arn": arn}

    class Connection:
        def client(self, service: str) -> object:
            return Sts()

    return Connection()


def test_the_root_user_is_refused() -> None:
    with pytest.raises(CloudError, match="root user"):
        identity.resolve(_fake("arn:aws:iam::123456789012:root"))  # type: ignore[arg-type]


def test_a_federated_user_is_refused_with_a_next_step() -> None:
    with pytest.raises(CloudError, match="IAM user or an assumed role"):
        identity.resolve(_fake("arn:aws:sts::123456789012:federated-user/x"))  # type: ignore[arg-type]


def test_a_question_with_a_default_takes_it_when_there_is_no_terminal_to_ask() -> None:
    answer = prompts.ask(
        "Limit", "--month-limit-usd", prompts.MONEY, "a number", given=None, default="5"
    )
    assert answer == "5"
