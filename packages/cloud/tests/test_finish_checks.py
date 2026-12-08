"""What `finish` checks in the outputs, one refusal to a row, against a small fake of the calls the
checks make. The commands that use them run against the stand-in in test_finish*.py."""

import base64
import dataclasses
from collections.abc import Callable
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from sample_outputs import SCOPES, outputs_of
from sample_record import record as sample

from relay_cloud import existing, finish_outputs, finish_step, prompts
from relay_cloud.errors import CloudError

POOL = "us-west-2_Abcdefghi"
API_CODE = base64.b64encode(bytes.fromhex("aaaaaaaaaaaa" + "00" * 26)).decode()
BROKER_CODE = base64.b64encode(bytes.fromhex("bbbbbbbbbbbb" + "00" * 26)).decode()
OTHER_CODE = base64.b64encode(bytes.fromhex("cccccccccccc" + "00" * 26)).decode()
RECORD = dataclasses.replace(
    sample(),
    api_artifact={
        "s3_bucket": "relay-tfstate-abc",
        "s3_key": "artifacts/relay-api-aaaaaaaaaaaa.zip",
        "s3_object_version": "v1",
    },
    broker_artifact={
        "s3_bucket": "relay-tfstate-abc",
        "s3_key": "artifacts/relay-broker-bbbbbbbbbbbb.zip",
        "s3_object_version": "v2",
    },
)


def denied(action: str, code: str = "AccessDenied") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "no"}}, action)


class World:
    """Everything the checks read, as one good install, for a row to change one fact of."""

    def __init__(self) -> None:
        self.codes = {
            "relay-api": API_CODE,
            "relay-lifecycle": API_CODE,
            "relay-notify": API_CODE,
            "relay-github-token": BROKER_CODE,
        }
        self.zone, self.disk_zone = "us-west-2a", "us-west-2a"
        self.tags = [{"Key": "Name", "Value": "relay-worker"}]
        self.placement = True
        self.domain = "relay-abcd"
        self.client_names = {
            "abcdefghij1234567890": "relay-dashboard",
            "bcdefghij12345678901": "relay-cli",
        }
        self.scopes = ["runs:read", "runs:write"]
        self.alias_domain = "d111111abcdef8.cloudfront.net"
        self.origin = "relay-dashboard-0123abcd.s3.us-west-2.amazonaws.com"
        self.fail: dict[str, ClientError] = {}
        self.named = {
            "RELAY_INPUTS_BUCKET": "relay-inputs-0123abcd",
            "RELAY_EVIDENCE_BUCKET": "relay-evidence-0123abcd",
            "RELAY_REPORTS_BUCKET": "relay-reports-0123abcd",
        }
        self.attached = ["i-0123456789abcdef0"]
        self.disk_tags = [{"Key": "Name", "Value": "relay-worker-data"}]

    def lam(self) -> Any:
        return Calls(self, {"get_function_configuration": self.function})

    def function(self, FunctionName: str) -> dict[str, Any]:  # noqa: N803
        return {
            "CodeSha256": self.codes[FunctionName],
            "Environment": {"Variables": self.named},
        }

    def calls(self, name: str) -> Any:
        table: dict[str, dict[str, Callable[..., Any]]] = {
            "lambda": {"get_function_configuration": self.function},
            "s3": {"head_bucket": lambda **_: {}},
            "ec2": {
                "describe_instances": lambda **_: {
                    "Reservations": [
                        {
                            "Instances": [
                                {
                                    **(
                                        {"Placement": {"AvailabilityZone": self.zone}}
                                        if self.placement
                                        else {}
                                    ),
                                    "Tags": self.tags,
                                }
                            ]
                        }
                    ]
                },
                "describe_volumes": lambda **_: {
                    "Volumes": [
                        {
                            "AvailabilityZone": self.disk_zone,
                            "Attachments": [{"InstanceId": i} for i in self.attached],
                            "Tags": self.disk_tags,
                        }
                    ]
                },
            },
            "cognito-idp": {
                "describe_user_pool": lambda **_: {"UserPool": {"Domain": self.domain}},
                "describe_user_pool_client": lambda ClientId, **_: {  # noqa: N803
                    "UserPoolClient": {"ClientName": self.client_names[ClientId]}
                },
                "list_resource_servers": lambda **_: {
                    "ResourceServers": [
                        {
                            "Identifier": "relay-api",
                            "Scopes": [{"ScopeName": s} for s in self.scopes],
                        }
                    ]
                },
            },
            "cloudfront": {
                "get_distribution": lambda **_: {
                    "Distribution": {
                        "DomainName": self.alias_domain,
                        "DistributionConfig": {
                            "Aliases": {"Items": []},
                            "Origins": {"Items": [{"DomainName": self.origin}]},
                        },
                    }
                }
            },
        }
        return Calls(self, table[name])

    def connection(self) -> Any:
        return Fake(self)


class Calls:
    def __init__(self, world: World, table: dict[str, Callable[..., Any]]) -> None:
        self.world, self.table = world, table

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def call(**options: Any) -> Any:
            if name in self.world.fail:
                raise self.world.fail[name]
            return self.table[name](**options)

        return call


class Fake:
    def __init__(self, world: World) -> None:
        self.world = world

    def client(self, name: str) -> Any:
        return self.world.calls(name)


def good() -> dict[str, Any]:
    values = outputs_of("us-west-2a")
    values["api_scopes"] = list(SCOPES)
    return values


FOUND = existing.Found(
    function="relay-api",
    table="relay-main",
    pools={POOL: "relay-owner"},
    apis={"abcdefghij": "relay-api"},
    distributions={"EABCDEFGHIJKL": "relay dashboard"},
)


GOOD_CLIENTS: dict[str, Any] = {
    "dashboard_client_id": "abcdefghij1234567890",
    "cli_client_id": "bcdefghij12345678901",
}


def fixed(**changes: Any) -> dict[str, Any]:
    """The outputs with their settings text made again, so a row changes one fact only."""
    values = {**good(), **GOOD_CLIENTS, **changes}
    values["cli_env"] = finish_outputs.settings_text(values)
    return values


FORMS: dict[str, dict[str, Any]] = {
    "an address with a port": {
        "api_url": "https://abcdefghij.execute-api.us-west-2.amazonaws.com:8443"
    },
    "an address urlsplit refuses": {"dashboard_url": "https://[::1/"},
    "an address that is not https": {
        "auth_url": "http://relay-abcd.auth.us-west-2.amazoncognito.com"
    },
    "a scope with a line break": {
        "api_scopes": ["relay-api/runs:read\nRELAY_X=1", "relay-api/runs:write"]
    },
    "a scope with a space": {"api_scopes": ["relay-api/runs:read ", "relay-api/runs:write"]},
    "a pool of another region": {"user_pool_id": "eu-west-1_Abcdefghi"},
    "an issuer of another pool": {
        "issuer_url": "https://cognito-idp.us-west-2.amazonaws.com/us-west-2_Zzzzzzzzz"
    },
    "a function of another prefix": {"api_function_name": "other-api"},
    "a notify function of another prefix": {"notify_function_name": "other-notify"},
    "a digest that is not a digest": {"module_digest": "not a digest"},
    "buckets of another suffix": {
        "bucket_names": {
            "inputs": "relay-inputs-ffffffff",
            "evidence": "relay-evidence-0123abcd",
            "reports": "relay-reports-0123abcd",
        }
    },
    "a bucket of another purpose": {
        "bucket_names": {"inputs": "relay-inputs-0123abcd", "evidence": "relay-inputs-0123abcd"}
    },
    "buckets that are not an object": {"bucket_names": ["relay-inputs-0123abcd"]},
}


@pytest.mark.parametrize("name", list(FORMS))
def test_an_output_of_the_wrong_form_is_refused(name: str) -> None:
    with pytest.raises(CloudError) as raised:
        finish_outputs.check_forms({**good(), **FORMS[name]}, RECORD)
    assert "I changed nothing." in str(raised.value)


def test_a_cli_env_with_a_line_the_other_outputs_do_not_give_is_refused() -> None:
    values = good()
    values["cli_env"] += "RELAY_API_URL=https://elsewhere.example\n"
    with pytest.raises(CloudError, match="cli_env is not what the other outputs make"):
        finish_outputs.check_forms(values, RECORD)


def test_a_function_that_does_not_name_the_buckets_of_the_outputs_is_refused() -> None:
    world = World()
    world.named = {**world.named, "RELAY_REPORTS_BUCKET": "relay-reports-ffffffff"}
    with pytest.raises(CloudError, match="does not name the reports bucket"):
        run(world)


def test_a_disk_that_is_not_the_workers_is_refused_unless_it_is_detached_and_named_for_it() -> None:
    world = World()
    world.attached = ["i-0aaaaaaaaaaaaaaaa"]
    with pytest.raises(CloudError, match="is not attached to this install's worker"):
        run(world)
    world.attached = []
    world.disk_tags = []
    with pytest.raises(CloudError, match="does not carry its name"):
        run(world)
    world.disk_tags = [{"Key": "Name", "Value": "relay-worker-data"}]
    run(world)


def run(world: World, **changes: Any) -> None:
    values = fixed(**changes)
    outputs = finish_outputs.check_forms(values, RECORD)
    finish_outputs.check_found(world.connection(), outputs, RECORD, FOUND, {})


def clients(world: World) -> World:
    world.client_names = {
        "abcdefghij1234567890": "relay-dashboard",
        "bcdefghij12345678901": "relay-cli",
    }
    return world


def test_what_the_account_confirms_is_accepted() -> None:
    run(clients(World()))


def test_a_pool_whose_sign_in_domain_is_not_the_one_in_auth_url_is_refused() -> None:
    world = clients(World())
    world.domain = "another-pool"
    with pytest.raises(CloudError, match="not the sign-in address of this install's user pool"):
        run(world)


def test_two_clients_that_are_swapped_are_refused() -> None:
    world = clients(World())
    with pytest.raises(CloudError, match="is not this install's relay-dashboard app client"):
        run(world, dashboard_client_id="bcdefghij12345678901", cli_client_id="abcdefghij1234567890")


def test_scopes_that_are_not_the_resource_server_s_own_are_refused() -> None:
    world = clients(World())
    world.scopes = ["runs:read"]
    with pytest.raises(CloudError, match="not the scopes of this install's own resource server"):
        run(world)


def test_a_machine_without_the_workers_name_is_refused() -> None:
    world = clients(World())
    world.tags = [{"Key": "Name", "Value": "someone-else"}]
    with pytest.raises(CloudError, match="is not this install's worker"):
        run(world)


def test_a_disk_in_another_zone_is_refused() -> None:
    world = clients(World())
    world.disk_zone = "us-west-2b"
    with pytest.raises(CloudError, match="its disk in us-west-2b"):
        run(world)


def test_a_dashboard_address_of_another_distribution_is_refused() -> None:
    world = clients(World())
    world.alias_domain = "d999999zzzzzzz.cloudfront.net"
    with pytest.raises(CloudError, match="not an address of this install's dashboard"):
        run(world)


def test_a_bucket_that_the_distribution_does_not_serve_is_refused() -> None:
    world = clients(World())
    world.origin = "somebody-elses-bucket.s3.us-west-2.amazonaws.com"
    with pytest.raises(CloudError, match="not the bucket this install's dashboard distribution"):
        run(world)


def test_code_that_is_not_a_recorded_package_is_refused_unless_the_commit_file_records_it() -> None:
    world = clients(World())
    world.codes["relay-lifecycle"] = OTHER_CODE
    with pytest.raises(CloudError, match="does not run a package"):
        run(world)
    outputs = finish_outputs.check_forms(fixed(), RECORD)
    finish_outputs.check_found(world.connection(), outputs, RECORD, FOUND, {OTHER_CODE: "a" * 40})


CALLS = {
    "get_function_configuration": "lambda:GetFunctionConfiguration",
    "head_bucket": "s3:ListBucket",
    "describe_instances": "ec2:DescribeInstances",
    "describe_volumes": "ec2:DescribeVolumes",
    "describe_user_pool": "cognito-idp:DescribeUserPool",
    "describe_user_pool_client": "cognito-idp:DescribeUserPoolClient",
    "list_resource_servers": "cognito-idp:ListResourceServers",
    "get_distribution": "cloudfront:GetDistribution",
}


@pytest.mark.parametrize("call", list(CALLS))
def test_a_denied_call_names_the_permission_that_is_missing(call: str) -> None:
    world = clients(World())
    world.fail[call] = denied(call)
    with pytest.raises(CloudError) as raised:
        run(world)
    text = " ".join(str(raised.value).split())
    assert f"The profile may not call {CALLS[call]}" in text
    assert f"Allow {CALLS[call]} and run me again" in text
    assert "run me again." in text


def test_a_distribution_that_is_not_there_is_not_found_and_not_an_error_to_retry() -> None:
    world = clients(World())
    world.fail["get_distribution"] = denied("get_distribution", "NoSuchDistribution")
    with pytest.raises(CloudError, match="not in this account"):
        run(world)


def test_an_error_that_is_not_a_denial_says_what_answered_and_to_run_again() -> None:
    world = clients(World())
    world.fail["describe_volumes"] = denied("describe_volumes", "InternalError")
    with pytest.raises(CloudError, match="ec2:DescribeVolumes answered InternalError") as raised:
        run(world)
    assert "I changed nothing. Run me again." in str(raised.value)


def test_a_connection_error_says_it_could_not_reach_aws_and_to_run_again() -> None:
    world = clients(World())
    world.fail["describe_user_pool"] = EndpointConnectionError(endpoint_url="https://x")  # type: ignore[assignment]
    with pytest.raises(CloudError, match="couldn't reach AWS for cognito-idp:DescribeUserPool"):
        run(world)


def test_an_answer_without_a_field_is_a_sentence_that_names_the_field() -> None:
    world = clients(World())
    world.placement = False
    with pytest.raises(CloudError, match=r"without the field Placement\.AvailabilityZone"):
        run(world)


def test_a_bucket_that_answers_403_for_the_expected_owner_is_either_another_account_or_a_missing_permission() -> (
    None
):
    world = clients(World())
    world.fail["head_bucket"] = denied("head_bucket", "403")
    with pytest.raises(
        CloudError, match=r"Either it is not account .* or the profile may not call s3:ListBucket"
    ):
        run(world)


def test_a_run_that_has_to_ask_about_the_app_without_a_terminal_says_how_to_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_terminal() -> bool:
        raise CloudError("There is no terminal to type yes in.")

    monkeypatch.setattr(prompts, "confirm", no_terminal)
    with pytest.raises(CloudError, match="run me again with --github-app skip"):
        finish_step._ask_yes("outputs.json", True)
    with pytest.raises(CloudError) as plain:
        finish_step._ask_yes("outputs.json", False)
    assert "--github-app skip" not in str(plain.value)


class Topics:
    def __init__(self, pending: set[str], denied_topics: set[str] | None = None) -> None:
        self.pending, self.denied = pending, denied_topics or set()

    def client(self, name: str) -> Any:
        return self

    def get_paginator(self, name: str) -> Any:
        return self

    def paginate(self, TopicArn: str) -> list[dict[str, Any]]:  # noqa: N803
        topic = TopicArn.rsplit(":", 1)[1]
        if topic in self.denied:
            raise denied("ListSubscriptionsByTopic")
        arn = "PendingConfirmation" if topic in self.pending else "arn:aws:sns:x"
        return [{"Subscriptions": [{"Endpoint": RECORD.owner_email, "SubscriptionArn": arn}]}]


class Who:
    caller_arn = "arn:aws:iam::123456789012:user/owner"


@pytest.mark.parametrize(
    ("pending", "denied_topics", "expected"),
    [
        (set(), set(), False),
        ({"relay-owner"}, set(), True),
        ({"relay-owner-alarms"}, set(), True),
        (set(), {"relay-owner-alarms"}, True),
    ],
)
def test_the_confirm_the_emails_line_looks_at_the_owner_topic_and_the_alarm_topic(
    pending: set[str],
    denied_topics: set[str],
    expected: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topics = Topics(pending, denied_topics)
    assert finish_step._pending_notices(topics, Who(), RECORD) is expected  # type: ignore[arg-type]
    said = capsys.readouterr().out
    assert ("may not call sns:ListSubscriptionsByTopic" in said) == bool(denied_topics)
