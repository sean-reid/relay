import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from boto3.exceptions import S3UploadFailedError
from botocore.exceptions import ClientError

from relay_cloud import (
    artifacts,
    costs,
    dashboard,
    envfile,
    existing,
    identity,
    plans,
    prompts,
    screen,
    steps,
    tofu,
    tools,
)
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.checkout import Checkout
from relay_cloud.errors import CloudError
from relay_cloud.layout import Layout
from relay_cloud.settings import Settings
from relay_cloud.standin import StandIn
from relay_cloud.tofu import Tofu, prepare, provider_override
from repo_fixture import Repo, isolated_git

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
        CloudError,
        match="didn't make, or uses the names one would use: the function relay-api, the table relay-main",
    ):
        existing.refuse_if_not_ours(found, None, None, TARGET)


def test_settings_for_another_prefix_or_account_are_not_proof() -> None:
    found = existing.Found(function="relay-api")
    with pytest.raises(CloudError):
        existing.refuse_if_not_ours(found, made_here("other"), None, TARGET)


def test_our_settings_do_not_cover_a_function_with_no_state_to_record_it() -> None:
    with pytest.raises(CloudError, match="the function relay-api is in the account"):
        existing.refuse_if_not_ours(existing.Found(function="relay-api"), made_here(), None, TARGET)


def state_with(*pairs: tuple[str, str, str]) -> str:
    resources = [
        {"type": kind, "instances": [{"attributes": {attribute: name}}]}
        for kind, attribute, name in pairs
    ]
    return json.dumps({"resources": resources})


FUNCTION = ("aws_lambda_function", "function_name", "relay-api")
TABLE = ("aws_dynamodb_table", "name", "relay-main")
ROLE = ("aws_iam_role", "name", "relay-api")


def test_what_the_state_records_is_matched_by_type_and_name_not_by_text() -> None:
    state = state_with(FUNCTION, TABLE, ROLE)
    found = existing.Found(function="relay-api", table="relay-main", role="relay-api")
    existing.refuse_if_not_ours(found, made_here(), state, TARGET)
    lookalike = '{"resources": [], "note": "relay-api relay-main"}'
    with pytest.raises(
        CloudError,
        match="the function relay-api, the table relay-main, the IAM role relay-api are in the account",
    ):
        existing.refuse_if_not_ours(found, made_here(), lookalike, TARGET)


def test_a_key_the_owner_added_under_relay_is_never_a_leftover() -> None:
    state = state_with(FUNCTION, TABLE, ROLE)
    found = existing.Found(
        parameters=["/relay/secrets/model_key", "/relay/config/month_limit_usd"],
        function="relay-api",
        table="relay-main",
        role="relay-api",
    )
    existing.refuse_if_not_ours(found, made_here(), state, TARGET)
    existing.refuse_if_not_ours(
        existing.Found(parameters=["/relay/secrets/k"]), made_here(), state, TARGET
    )
    with pytest.raises(CloudError, match="didn't make"):
        existing.refuse_if_not_ours(found, None, state, TARGET)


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
    layout = Layout.for_target(tmp_path / ".relay", "123456789012", "us-west-2", "relay")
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


@pytest.mark.parametrize(
    ("answer", "goes_ahead"),
    [("yes", True), (" yes ", True), ("y", False), ("YES", False), ("no", False), ("", False)],
)
def test_only_the_word_yes_goes_ahead(
    monkeypatch: pytest.MonkeyPatch, answer: str, goes_ahead: bool
) -> None:
    monkeypatch.setattr(prompts, "interactive", lambda: True)
    assert prompts.confirm(lambda _: answer) is goes_ahead


def test_a_closed_input_at_the_question_is_not_a_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prompts, "interactive", lambda: True)

    def closed(_: str) -> str:
        raise EOFError

    assert prompts.confirm(closed) is False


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
    assert "Dashboard: a CloudFront site and the bucket behind it (1 resource)" in text
    assert "Data: " in text
    assert "API: " in text
    assert "nothing else in this plan bills by the hour" in text
    assert "no confirmed prices" not in text
    assert "$" not in text.split("Month limit")[0]
    assert "Month limit on model spend: $5" in text
    assert "Nothing has been changed in AWS so far" in text
    assert "upload 12 files" in text
    assert "a temporary password from Cognito" in text
    assert "SNS subscription" not in text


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


def _entry(address: str, type_: str, actions: list[str], **change: object) -> dict[str, object]:
    return {
        "address": address,
        "type": type_,
        "mode": "managed",
        "change": {"actions": actions, **change},
    }


def test_a_plan_that_imports_or_moves_is_refused() -> None:
    importing = {
        "resource_changes": [_entry("aws_sns_topic.a", "t", ["no-op"], importing={"id": "x"})]
    }
    with pytest.raises(CloudError, match=r"imports or moves aws_sns_topic\.a"):
        plans.summarize(importing)
    moved = _entry("aws_sns_topic.b", "t", ["no-op"])
    moved["previous_address"] = "aws_sns_topic.old"
    with pytest.raises(CloudError, match=r"imports or moves aws_sns_topic\.b"):
        plans.summarize({"resource_changes": [moved]})


def test_the_move_into_the_relay_module_is_not_a_change_and_its_addresses_are_shown_bare() -> None:
    moved = _entry("module.relay.aws_sns_topic.owner", "aws_sns_topic", ["no-op"])
    moved["previous_address"] = "aws_sns_topic.owner"
    updated = _entry("module.relay.aws_s3_bucket.dashboard", "aws_s3_bucket", ["update"])
    updated["previous_address"] = "aws_s3_bucket.dashboard"
    plan = plans.summarize({"resource_changes": [moved, updated]})
    assert plan.changes == {"aws_s3_bucket.dashboard": ("update",)}
    assert plan.moved == 2
    old = _entry("module.relay.aws_s3_bucket_lifecycle_configuration.inputs", "t", ["no-op"])
    old["previous_address"] = 'aws_s3_bucket_lifecycle_configuration.inputs_reports["inputs"]'
    assert plans.summarize({"resource_changes": [old]}).moved == 1
    wrong = _entry("module.relay.aws_s3_bucket_lifecycle_configuration.reports", "t", ["no-op"])
    wrong["previous_address"] = 'aws_s3_bucket_lifecycle_configuration.inputs_reports["inputs"]'
    with pytest.raises(CloudError, match="imports or moves"):
        plans.summarize({"resource_changes": [wrong]})
    elsewhere = _entry("module.relay.aws_sns_topic.owner", "aws_sns_topic", ["no-op"])
    elsewhere["previous_address"] = "aws_sns_topic.other"
    with pytest.raises(CloudError, match="imports or moves"):
        plans.summarize({"resource_changes": [elsewhere]})


def test_a_bare_address_and_the_same_one_in_the_module_are_both_kept() -> None:
    gone = _entry("aws_sns_topic.owner", "aws_sns_topic", ["delete"])
    made = _entry("module.relay.aws_sns_topic.owner", "aws_sns_topic", ["create"])
    plan = plans.summarize({"resource_changes": [gone, made]})
    assert plan.changes == {
        "aws_sns_topic.owner": ("delete",),
        "module.relay.aws_sns_topic.owner": ("create",),
    }
    assert plan.moved == 0
    with pytest.raises(CloudError, match="delete or replace 1"):
        plans.refuse_removals(plan)


def test_an_update_is_compared_by_the_values_it_would_set_but_not_the_package_location() -> None:
    def plan(**after: object) -> plans.Plan:
        entry = _entry("aws_lambda_function.api", "aws_lambda_function", ["update"], after=after)
        return plans.summarize({"resource_changes": [entry]})

    base = {"memory_size": 512, "filename": "/a/relay-api.zip", "s3_key": None}
    same = {"memory_size": 512, "filename": None, "s3_key": "artifacts/x.zip"}
    plans.require_same(plan(**base), plan(**same))
    with pytest.raises(CloudError, match="values it would set differ"):
        plans.require_same(plan(**base), plan(**{**same, "memory_size": 1024}))


def _api_update(before: dict[str, object], after: dict[str, object]) -> plans.Plan:
    entry = _entry(
        "aws_lambda_function.api",
        "aws_lambda_function",
        ["update"],
        before=before,
        after=after,
    )
    return plans.summarize({"resource_changes": [entry]})


def test_a_changed_environment_of_the_api_function_goes_live_by_a_republish() -> None:
    api = _api_update({"environment": [{"a": "1"}]}, {"environment": [{"a": "2"}]})
    plans.refuse_unpublished(api)
    assert plans.goes_live_by_republish(api)


def test_any_other_change_to_the_api_function_is_not_made_by_this_command() -> None:
    api = _api_update(
        {"memory_size": 128, "environment": []}, {"memory_size": 256, "environment": []}
    )
    with pytest.raises(CloudError, match=r"memory_size.*deploy_api\.py --republish"):
        plans.refuse_unpublished(api)
    other = plans.summarize(
        {"resource_changes": [_entry("aws_s3_bucket.dashboard", "b", ["update"])]}
    )
    plans.refuse_unpublished(other)
    assert not plans.goes_live_by_republish(other)


class _Pages:
    def __init__(self, pages: list[dict[str, object]]) -> None:
        self.pages = pages
        self.calls: list[dict[str, object]] = []

    def get_parameters_by_path(self, **options: object) -> dict[str, object]:
        self.calls.append(options)
        return self.pages[len(self.calls) - 1]


def test_an_empty_page_with_a_next_token_does_not_end_the_look() -> None:
    ssm = _Pages([{"Parameters": [], "NextToken": "t1"}, {"Parameters": [{"Name": "/relay/a"}]}])
    assert existing._parameters(ssm) == ["/relay/a"]
    assert ssm.calls[1]["NextToken"] == "t1"
    assert existing._parameters(_Pages([{"Parameters": []}])) == []


def test_what_a_stopped_run_left_behind_is_named_and_not_called_someone_elses() -> None:
    ours = made_here()
    with pytest.raises(
        CloudError,
        match=r"the IAM role relay-api is in the account, and OpenTofu's state does not record it",
    ) as raised:
        existing.refuse_if_not_ours(
            existing.Found(role="relay-api"), ours, state_with(FUNCTION), TARGET
        )
    assert "can't tell it from another thing that uses the name" in str(raised.value)
    assert "won't adopt or delete" in str(raised.value)


def test_an_endpoint_variable_of_either_family_is_refused_and_stripped() -> None:
    with pytest.raises(CloudError, match="RELAY_AWS_ENDPOINT_S3 is set"):
        refuse_endpoint_variables({"RELAY_AWS_ENDPOINT_S3": "http://127.0.0.1:1"})
    environ = {
        "PATH": "/bin",
        "RELAY_AWS_ENDPOINT_S3": "http://127.0.0.1:1",
        "TF_CLI_CONFIG_FILE": "/x",
        "TF_ENCRYPTION": "x",
        "AWS_S3_ENDPOINT": "x",
        "AWS_STS_ENDPOINT": "x",
        "AWS_IAM_ENDPOINT": "x",
        "AWS_DYNAMODB_ENDPOINT": "x",
    }
    for env in (
        Connection("p", "us-west-2").tofu_env(environ),
        Connection("p", "us-west-2").dashboard_env(environ),
    ):
        leaked = [n for n in env if n in environ and n != "PATH"]
        assert leaked == []


def test_npm_git_and_the_package_script_get_no_aws_variable() -> None:
    plain = without_aws(
        {
            "PATH": "/bin",
            "AWS_PROFILE": "p",
            "AWS_REGION": "r",
            "RELAY_AWS_ENDPOINT_S3": "x",
            "HOME": "/h",
        }
    )
    assert plain == {"PATH": "/bin", "HOME": "/h"}


def test_the_costs_state_no_prices() -> None:
    plan = plans.summarize(
        {"resource_changes": [_entry("aws_instance.w", "aws_instance", ["create"])]}
    )
    assert costs.cost_lines([plan])[0].startswith("While idle: an EC2 machine bill")
    assert not hasattr(costs, "PRICES")


def test_the_lock_message_gives_a_command_that_runs_as_typed(tmp_path: Path) -> None:
    runner = Tofu(
        workdir=tmp_path / "my dir" / "platform",
        data_dir=tmp_path / "my dir" / "data-platform",
        env={"AWS_PROFILE": "work", "AWS_REGION": "us-west-2"},
        say=print,
    )
    text = "Error: Error acquiring the state lock\n\nLock Info:\n  ID:        3f2a-11\n  Path: x\n"
    message = str(runner._failure("applying", text))
    assert "tofu -chdir='" in message
    assert "my dir/platform' force-unlock 3f2a-11" in message
    assert "TF_DATA_DIR='" in message
    assert "AWS_PROFILE=work" in message


def test_a_new_account_that_cloudfront_has_not_verified_gets_a_plain_hint(tmp_path: Path) -> None:
    runner = Tofu(tmp_path, tmp_path, {}, print)
    text = "Error: creating CloudFront Distribution: AccessDenied: Your account must be verified before you can add new CloudFront resources."
    message = str(runner._failure("applying the plan", text))
    assert "Ask AWS Support" in message
    assert "stays" in message
    assert "run me again" in message
    assert "made and not recorded" in message


def test_the_provider_override_pins_the_account_on_every_aws_provider() -> None:
    text = provider_override("123456789012", None, ("us_east_1",))
    assert text.count('allowed_account_ids = ["123456789012"]') == 2
    assert 'alias = "us_east_1"' in text


def test_only_tracked_files_are_copied_into_the_private_infra_directory(tmp_path: Path) -> None:
    with isolated_git(tmp_path / "git-home"):
        (tmp_path / "git-home").mkdir()
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        repo.write(
            "infra/platform/main.tf", 'provider "aws" {\n}\nprovider "aws" {\n  alias = "east"\n}\n'
        )
        repo.commit("first")
        repo.write("infra/platform/scratch.tf", "untracked\n")
        repo.write("infra/platform/stray_override.tf", "untracked\n")
        target = tmp_path / "private"
        prepare(Checkout(repo.root), "infra/platform", target, "123456789012", None)
        names = sorted(path.name for path in target.iterdir())
        assert names == ["main.tf", "relay_cloud_provider_override.tf"]
        override = (target / "relay_cloud_provider_override.tf").read_text()
        assert 'alias = "east"' in override


def test_a_module_the_infra_calls_is_copied_beside_it_and_replaced_each_time(
    tmp_path: Path,
) -> None:
    with isolated_git(tmp_path / "git-home"):
        (tmp_path / "git-home").mkdir()
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        repo.write("infra/platform/main.tf", 'provider "aws" {\n}\n')
        repo.write("infra/relay/main.tf", "module\n")
        repo.commit("first")
        target = tmp_path / "private" / "platform"
        prepare(
            Checkout(repo.root), "infra/platform", target, "123456789012", None, ("infra/relay",)
        )
        beside = tmp_path / "private" / "relay"
        assert [path.name for path in beside.iterdir()] == ["main.tf"]
        (beside / "stale.tf").write_text("left from a run before\n")
        prepare(
            Checkout(repo.root), "infra/platform", target, "123456789012", None, ("infra/relay",)
        )
        assert [path.name for path in beside.iterdir()] == ["main.tf"]


def _prefix_ok(prefix: str) -> bool:
    return prompts.PREFIX.match(prefix) is not None


@pytest.mark.parametrize("prefix", ["my-aws-box", "amazonia", "cognito-dev", "awsdev"])
def test_a_prefix_cognito_would_refuse_as_a_domain_is_refused_now(prefix: str) -> None:
    assert not _prefix_ok(prefix)
    with pytest.raises(CloudError, match="not valid"):
        prompts.ask("p", "--name-prefix", prompts.PREFIX, "no aws", given=prefix)


def test_an_ordinary_prefix_is_still_accepted() -> None:
    assert _prefix_ok("relay")
    assert _prefix_ok("team-x1")


def _resource_types() -> set[str]:
    root = Path(__file__).resolve().parents[3] / "infra"
    found: set[str] = set()
    for path in [*root.glob("relay/*.tf"), *root.glob("bootstrap/*.tf")]:
        found |= set(re.findall(r'^resource "([a-z0-9_]+)"', path.read_text(), re.MULTILINE))
    return found


def test_every_resource_type_infra_can_make_has_a_known_cost_class() -> None:
    types = _resource_types()
    assert "aws_lambda_function" in types
    assert sorted(types - costs.KNOWN) == []


def test_a_type_with_no_cost_class_says_its_cost_is_not_known() -> None:
    plan = plans.summarize(
        {"resource_changes": [_entry("aws_new_thing.x", "aws_new_thing", ["create"])]}
    )
    assert costs.cost_lines([plan])[-1] == "Cost not known for: aws_new_thing."


def test_an_env_file_is_never_replaced_even_when_it_appears_late(tmp_path: Path) -> None:
    base = tmp_path / ".relay"
    base.mkdir()
    text = "RELAY_API_URL=https://api.example.com\n"
    tag = "123456789012-us-west-2-relay"
    assert envfile._create(base / "env", "RELAY_API_URL=https://first.example.com\n")
    assert not envfile._create(base / "env", text)
    assert (base / "env").read_text() == "RELAY_API_URL=https://first.example.com\n"
    first, how = envfile.save(text, base, tag)
    assert (first.name, how) == (f"env.{tag}", envfile.BESIDE)
    other = "RELAY_API_URL=https://third.example.com\n"
    second, _ = envfile.save(other, base, tag)
    assert second.name == f"env.{tag}.1"
    assert first.read_text() == text
    assert envfile.save(text, base, tag)[0] == first


def test_an_upload_that_comes_back_without_a_real_version_is_made_again(tmp_path: Path) -> None:
    package = tmp_path / "relay-api.zip"
    package.write_bytes(b"zip")

    class S3:
        def __init__(self) -> None:
            self.uploads = 0
            self.versions = ["null", "null", "3Lg"]

        def head_object(self, **_: object) -> dict[str, str]:
            if not self.uploads:
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return {"VersionId": self.versions[self.uploads - 1]}

        def upload_file(self, *_: object, **__: object) -> None:
            self.uploads += 1

    s3 = S3()
    key, version = artifacts.upload(s3, "bucket", package, "123456789012", attempts=4, pause=0)
    assert version == "3Lg"
    assert s3.uploads == 3
    assert key.startswith("artifacts/relay-api-")
    never = S3()
    never.versions = ["null"] * 4
    with pytest.raises(CloudError, match="no version id after 3 tries"):
        artifacts.upload(never, "bucket", package, "123456789012", attempts=3, pause=0)


def test_an_upload_error_from_boto3_itself_is_an_owner_message(tmp_path: Path) -> None:
    package = tmp_path / "relay-api.zip"
    package.write_bytes(b"zip")

    class S3:
        def head_object(self, **_: object) -> dict[str, str]:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

        def upload_file(self, *_: object, **__: object) -> None:
            raise S3UploadFailedError("Failed to upload")

    with pytest.raises(CloudError, match=r"couldn't upload the API package.*S3UploadFailedError"):
        artifacts.upload(S3(), "bucket", package, "123456789012", pause=0)


def test_a_cache_behind_the_bucket_is_pending_and_one_after_it_is_not() -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)

    class Pages:
        def __init__(self, pages: list[dict[str, object]]) -> None:
            self.pages = pages

        def paginate(self, **_: object) -> list[dict[str, object]]:
            return self.pages

    class Client:
        def __init__(self, pages: list[dict[str, object]]) -> None:
            self.pages = pages

        def get_paginator(self, _: str) -> Pages:
            return Pages(self.pages)

    uploads = Client([{"Contents": [{"LastModified": now}]}])

    def invalidations(*when: datetime) -> Client:
        return Client([{"InvalidationList": {"Items": [{"CreateTime": t} for t in when]}}])

    check = dashboard.invalidation_pending
    earlier, later = now - timedelta(hours=1), now + timedelta(hours=1)
    assert check(invalidations(), uploads, "b", "D", "1") is True
    assert check(invalidations(earlier), uploads, "b", "D", "1") is True
    assert check(invalidations(earlier, later), uploads, "b", "D", "1") is False
    just_before = now - timedelta(milliseconds=467)
    assert check(invalidations(just_before), uploads, "b", "D", "1") is False
    assert check(invalidations(now - timedelta(seconds=11)), uploads, "b", "D", "1") is True


def test_a_provider_the_scan_did_not_pin_stops_the_run_whatever_its_attribute_order(
    tmp_path: Path,
) -> None:
    def write(text: str) -> Path:
        directory = tmp_path / text[:8].strip().replace('"', "_").replace(" ", "_")
        directory.mkdir(exist_ok=True)
        (directory / "p.tf").write_text(text)
        return directory

    reordered = write(
        'provider "aws" {\n  alias  = "east"\n  region = "us-east-1"\n}\nprovider "aws" {\n  region = "us-west-2"\n}\n'
    )
    assert tofu._aliases(reordered) == ("east",)
    second_default = write(
        'provider "aws" {\n  region = "a"\n}\nprovider "aws" {\n  region = "b"\n}\n'
    )
    with pytest.raises(CloudError, match="provider I can't pin"):
        tofu._aliases(second_default)
    computed = write('provider "aws" {\n  region = "a"\n  alias = local.name\n}\n')
    with pytest.raises(CloudError, match="alias I can't read"):
        tofu._aliases(computed)
    odd = write('provider  "aws"  {\n  region = "a"\n}\n  # provider "aws" {\n')
    with pytest.raises(CloudError, match="provider I can't pin"):
        tofu._aliases(odd)


def test_creates_are_compared_by_value_and_an_update_names_what_changes() -> None:
    def plan(memory: int, package: str) -> plans.Plan:
        entry = _entry(
            "aws_lambda_function.api",
            "aws_lambda_function",
            ["create"],
            after={"memory_size": memory, "filename": package},
        )
        return plans.summarize({"resource_changes": [entry]})

    plans.require_same(plan(512, "/a.zip"), plan(512, "/b.zip"))
    with pytest.raises(CloudError, match="values it would set differ"):
        plans.require_same(plan(512, "/a.zip"), plan(1024, "/a.zip"))
    update = plans.summarize(
        {
            "resource_changes": [
                _entry(
                    "aws_s3_bucket.dashboard",
                    "aws_s3_bucket",
                    ["update"],
                    before={"tags_all": {}, "bucket": "b"},
                    after={"tags_all": {"a": "b"}, "bucket": "b"},
                )
            ]
        }
    )
    assert update.changed == {"aws_s3_bucket.dashboard": ["tags_all"]}


def test_a_bad_profile_in_the_environment_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    environ = {"AWS_PROFILE": "nope"}
    monkeypatch.setenv("AWS_PROFILE", "nope")
    with pytest.raises(CloudError, match="The profile nope is not in your AWS config"):
        steps._region(steps.Options(), environ)


class _Listing:
    def __init__(self, pages: list[dict[str, object]]) -> None:
        self.pages = pages

    def get_paginator(self, _: str) -> "_Listing":
        return self

    def paginate(self, **_: object) -> list[dict[str, object]]:
        return self.pages


def test_things_are_found_by_their_exact_name_and_listed_by_id() -> None:
    pools = _Listing(
        [
            {
                "UserPools": [
                    {"Id": "p1", "Name": "relay-owner"},
                    {"Id": "p2", "Name": "relay-owner-2"},
                ]
            }
        ]
    )
    found = existing._named(
        pools, "list_user_pools", ["UserPools"], "Cognito", "Id", "Name", "relay-owner"
    )
    assert found == {"p1": "relay-owner"}
    distributions = _Listing(
        [
            {"DistributionList": {"Items": [{"Id": "d1", "Comment": "relay dashboard"}]}},
            {"DistributionList": {}},
        ]
    )
    found = existing._named(
        distributions,
        "list_distributions",
        ["DistributionList", "Items"],
        "CloudFront",
        "Id",
        "Comment",
        "relay dashboard",
    )
    assert found == {"d1": "relay dashboard"}


def _state_of(kind: str, key: str, value: str) -> str:
    resources = [{"type": kind, "instances": [{"attributes": {key: value}}]}]
    return json.dumps({"resources": resources})


def test_a_second_user_pool_the_state_does_not_hold_is_named_and_not_called_relays() -> None:
    state = _state_of("aws_cognito_user_pool", "id", "p1")
    found = existing.Found(pools={"p1": "relay-owner", "p2": "relay-owner"})
    with pytest.raises(
        CloudError, match=r"the user pool relay-owner \(p2\) is in the account"
    ) as raised:
        existing.refuse_if_not_ours(found, made_here(), state, TARGET)
    assert "p1" not in str(raised.value)
    assert "can't tell it from another thing that uses the name" in str(raised.value)
    existing.refuse_if_not_ours(
        existing.Found(pools={"p1": "relay-owner"}), made_here(), state, TARGET
    )


def test_with_no_state_yet_every_kind_found_stops_the_run() -> None:
    for found in (
        existing.Found(apis={"a1": "relay-api"}),
        existing.Found(table="relay-main"),
        existing.Found(role="relay-api"),
    ):
        with pytest.raises(CloudError, match="does not record it"):
            existing.refuse_if_not_ours(found, made_here(), None, TARGET)
    existing.refuse_if_not_ours(existing.Found(), made_here(), None, TARGET)


def test_a_pool_that_is_not_ours_is_refused_as_a_name_in_use() -> None:
    with pytest.raises(
        CloudError, match="uses the names one would use: the distribution relay dashboard"
    ):
        existing.refuse_if_not_ours(
            existing.Found(distributions={"d1": "relay dashboard"}), None, None, TARGET
        )


def test_a_name_that_already_exists_is_not_shown_as_a_raw_error(tmp_path: Path) -> None:
    runner = Tofu(tmp_path, tmp_path, {}, print)
    text = "Error: creating CloudWatch Logs Log Group (/aws/lambda/relay-api): ResourceAlreadyExistsException: exists"
    message = str(runner._failure("applying the plan", text))
    assert "already exists" in message
    assert "I don't adopt or delete anything" in message
    assert "can also be something else that uses the name" in message


def test_a_provider_key_in_the_env_file_leaves_it_current_and_down_keeps_it(tmp_path: Path) -> None:
    base = tmp_path / ".relay"
    base.mkdir()
    mine = base / "env"
    text = "RELAY_API_URL=https://api.example.com\n"
    mine.write_text(f"{text}RELAY_PROVIDER_API_KEY=placeholder\n")
    mine.chmod(0o600)
    assert envfile.save(text, base, "relay") == (mine, envfile.CURRENT)
    assert envfile.remove(text, base, "relay") == ([], [mine])
    assert mine.exists()
