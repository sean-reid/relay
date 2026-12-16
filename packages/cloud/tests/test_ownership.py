"""What the ownership checks accept and refuse, on states written by hand.

A hand-written state is only as real as the checks read it; the tests that run `up` and then
`status` read a state OpenTofu wrote."""

import json
from typing import Any

import pytest

from relay_cloud import existing, inventory, ownership
from relay_cloud.aws import Connection
from relay_cloud.bucket import BucketState
from relay_cloud.errors import CloudError
from relay_cloud.identity import Identity
from relay_cloud.install import Install
from relay_cloud.settings import Settings

ACCOUNT = "123456789012"


def _resource(kind: str, name: str, attributes: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {
        "mode": "managed",
        "type": kind,
        "name": name,
        "provider": 'provider["registry.opentofu.org/hashicorp/aws"]',
        "instances": [{"attributes": attributes}],
        **more,
    }


def state_text(
    account: str = ACCOUNT,
    region: str = "us-west-2",
    prefix: str = "relay",
    module: str = "",
    routing: str | None = None,
) -> str:
    extra: dict[str, Any] = {"module": module} if module else {}
    resources = [
        {
            "mode": "data",
            "type": "aws_caller_identity",
            "name": "routing",
            "instances": [{"attributes": {"account_id": routing or account}}],
            **extra,
        },
        _resource(
            "aws_dynamodb_table",
            "main",
            {
                "name": f"{prefix}-main",
                "arn": f"arn:aws:dynamodb:{region}:{account}:table/{prefix}-main",
            },
            **extra,
        ),
        _resource(
            "aws_lambda_function",
            "api",
            {
                "function_name": f"{prefix}-api",
                "arn": f"arn:aws:lambda:{region}:{account}:function:{prefix}-api",
            },
            **extra,
        ),
        _resource(
            "aws_iam_role",
            "api",
            {"name": f"{prefix}-api", "arn": f"arn:aws:iam::{account}:role/{prefix}-api"},
            **extra,
        ),
        _resource("aws_s3_bucket", "dashboard", {"id": f"{prefix}-dashboard-ab12cd34"}, **extra),
    ]
    return json.dumps({"resources": resources, "outputs": {"topic_arn": {"value": "arn:x"}}})


def an_install(
    state: str | None, *, found: existing.Found | None = None, **options: Any
) -> Install:
    stored = Settings(
        account=options.get("settings_account", ACCOUNT),
        region="us-west-2",
        name_prefix=options.get("settings_prefix", "relay"),
        owner_email="owner@example.com",
        month_limit_usd="5",
        created_by=options.get("created_by", "relay-cloud"),
    )
    return Install(
        connection=Connection(None, "us-west-2"),
        identity=Identity(ACCOUNT, "arn:aws:iam::123456789012:user/owner", "arn"),
        prefix="relay",
        bucket=BucketState(
            "relay-tfstate-x",
            exists=options.get("exists", True),
            problems=options.get("problems", []),
        ),
        location=options.get("location", "us-west-2"),
        settings=options.get("settings", stored),
        state=state,
        removing=False,
        found=found or existing.Found(),
    )


@pytest.mark.parametrize("module", ["", "module.relay"])
def test_a_state_made_here_is_accepted_with_or_without_a_module_in_its_addresses(
    module: str,
) -> None:
    found = ownership.verify(an_install(state_text(module=module)))
    assert found.account == ACCOUNT
    assert {r.module for r in found.resources} == {module}
    assert found.one("aws_dynamodb_table", "main") is not None


@pytest.mark.parametrize(
    ("install", "message"),
    [
        (an_install(None, exists=False), "there is no state bucket relay-tfstate-x"),
        (an_install(None, problems=["versioning is not enabled"]), "versioning is not enabled"),
        (an_install(None, location="eu-west-1"), "is in eu-west-1, not in us-west-2"),
        (an_install(None, settings=None), "holds no settings from this command"),
        (an_install(None, created_by="someone"), "say someone"),
        (an_install(None, settings_account="210987654321"), "account 210987654321"),
        (an_install(None, settings_prefix="other"), "prefix other"),
        (an_install(None), "holds no platform state"),
        (an_install(state_text(account="210987654321")), "made in 210987654321"),
        (an_install(state_text(routing="210987654321")), "123456789012, 210987654321"),
        (an_install(state_text(region="eu-west-1")), "copied from another region"),
        (an_install(state_text(prefix="other")), "not named for the prefix relay"),
        (an_install("{"), "not something I can read"),
    ],
)
def test_an_install_that_is_not_proved_is_refused(install: Install, message: str) -> None:
    with pytest.raises(CloudError, match=message):
        ownership.verify(install)


def test_something_found_by_name_that_the_state_does_not_record_is_refused() -> None:
    found = existing.Found(table="relay-main", pools={"us-west-2_other": "relay-owner"})
    with pytest.raises(CloudError, match=r"the user pool relay-owner \(us-west-2_other\) is in"):
        ownership.verify(an_install(state_text(), found=found))
    held = existing.Found(table="relay-main", function="relay-api", role="relay-api")
    assert ownership.verify(an_install(state_text(), found=held)).account == ACCOUNT


def test_a_state_with_nothing_left_in_it_needs_no_account_to_prove() -> None:
    empty = json.dumps({"resources": [], "outputs": {}})
    assert ownership.verify(an_install(empty)).resources == ()


def test_the_aliases_a_state_records_are_read_from_its_providers() -> None:
    aliased = _resource("aws_acm_certificate", "dashboard", {"id": "c"})
    aliased["provider"] = 'provider["registry.opentofu.org/hashicorp/aws"].us_east_1'
    found = inventory.parse(json.dumps({"resources": [aliased]}))
    assert found.aliases() == ["us_east_1"]
    assert found.regions() == set()


class _Ssm:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.asked: list[str] = []

    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803
        from botocore.exceptions import ClientError

        self.asked.append(Name)
        if Name not in self.values:
            raise ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
        return {"Parameter": {"Value": self.values[Name]}}


def test_parameters_that_name_another_table_are_not_this_installs_to_remove() -> None:
    found = inventory.parse(
        json.dumps(
            {
                "resources": [
                    _resource("aws_dynamodb_table", "main", {"name": "relay-main"}),
                    {
                        **_resource("aws_s3_bucket", "data", {"id": "relay-inputs-ab12cd34"}),
                        "instances": [
                            {
                                "index_key": "inputs",
                                "attributes": {"id": "relay-inputs-ab12cd34"},
                            }
                        ],
                    },
                ]
            }
        )
    )
    ours = _Ssm(
        {ownership.CONFIG_TABLE: "relay-main", ownership.CONFIG_INPUTS: "relay-inputs-ab12cd34"}
    )
    ownership.verify_parameters(ours, found)
    assert ours.asked == [ownership.CONFIG_TABLE, ownership.CONFIG_INPUTS]
    ownership.verify_parameters(_Ssm({}), found)
    with pytest.raises(CloudError, match=r"says other-main"):
        ownership.verify_parameters(_Ssm({ownership.CONFIG_TABLE: "other-main"}), found)
    with pytest.raises(CloudError, match=r"says other-inputs"):
        ownership.verify_parameters(_Ssm({ownership.CONFIG_INPUTS: "other-inputs"}), found)


def with_resources(*extra: dict[str, Any]) -> str:
    loaded = json.loads(state_text())
    loaded["resources"] += list(extra)
    return json.dumps(loaded)


def test_the_registry_and_build_project_are_accepted_under_the_prefix() -> None:
    state = with_resources(
        _resource("aws_ecr_repository", "image", {"name": "relay-lean"}, index_key="lean"),
        _resource("aws_codebuild_project", "images", {"name": "relay-images"}),
    )
    assert ownership.verify(an_install(state)).one("aws_codebuild_project", "images") is not None


@pytest.mark.parametrize(
    ("kind", "name", "attributes"),
    [
        ("aws_ecr_repository", "image", {"name": "other-lean"}),
        ("aws_codebuild_project", "images", {"name": "other-images"}),
        ("aws_codebuild_project", "images", {"name": "relay-something"}),
    ],
)
def test_a_registry_or_build_project_of_another_name_is_refused(
    kind: str, name: str, attributes: dict[str, Any]
) -> None:
    with pytest.raises(CloudError, match="not named for the prefix relay"):
        ownership.verify(an_install(with_resources(_resource(kind, name, attributes))))
