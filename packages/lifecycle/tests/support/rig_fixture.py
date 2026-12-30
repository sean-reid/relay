"""A real store on DynamoDB Local and S3, with EC2, SSM and SNS stubbed against the service models."""

import copy
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.stub import ANY, Stubber

import relay_lifecycle.connection as connection
from bundle_fixture import Bundle
from cloud_fixtures import _client as dynamodb_client
from records_fixture import OWNER, T0
from relay_domain.lifecycle import Alert
from relay_lifecycle.aws import Aws, bounded
from relay_lifecycle.connection import Store, open_store
from relay_lifecycle.handler import INSTANCE_PARAMETER, LIMIT_PARAMETER, TOPIC, tick

NOW = T0 + timedelta(days=1)
INSTANCE = "i-0123456789abcdef0"
TOPIC_ARN = "arn:aws:sns:us-east-1:123456789012:relay-owner"
INSTANCE_NAME = "/relay/lifecycle/instance_id"
LIMIT_NAME = "/relay/config/month_limit_usd"


def _client(service: str) -> Any:
    session: Any = boto3.session.Session(
        aws_access_key_id="fakeaccesskey",
        aws_secret_access_key="fakesecretkey",
        region_name="us-east-1",
    )
    return session.client(service)


@dataclass
class Rig:
    store: Store
    environ: dict[str, str]
    ec2: Any
    ssm: Any
    sns: Any
    stubs: tuple[Stubber, Stubber, Stubber]
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    now: datetime = NOW
    recording: bool = False
    history: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def record(self, client: Any) -> None:
        def note(params: dict[str, Any], model: Any, **_: Any) -> None:
            if self.recording:
                self.calls.append((model.name, copy.deepcopy(params)))

        client.meta.events.register("provide-client-params.*.*", note)

    @property
    def operations(self) -> list[str]:
        return [name for name, _ in self.calls]

    def parameters(self, limit: str | None = "40.00", instance: str | None = INSTANCE) -> None:
        for name, value in ((INSTANCE_NAME, instance), (LIMIT_NAME, limit)):
            if value is None:
                self.stubs[1].add_client_error(
                    "get_parameter", "ParameterNotFound", expected_params={"Name": name}
                )
            else:
                self.stubs[1].add_response(
                    "get_parameter",
                    {"Parameter": {"Name": name, "Type": "String", "Value": value}},
                    {"Name": name},
                )

    def instance(self, state: str, launched: datetime | None = None) -> None:
        code = {
            "pending": 0,
            "running": 16,
            "shutting-down": 32,
            "stopping": 64,
            "terminated": 48,
        }.get(state, 80)
        item = {"State": {"Name": state, "Code": code}}
        if launched is not None:
            item["LaunchTime"] = launched  # type: ignore[assignment]
        self.stubs[0].add_response(
            "describe_instances",
            {"Reservations": [{"Instances": [item]}]},
            {"InstanceIds": [INSTANCE]},
        )

    def start_accepted(self) -> None:
        self.stubs[0].add_response(
            "start_instances",
            {"StartingInstances": [{"InstanceId": INSTANCE}]},
            {"InstanceIds": [INSTANCE]},
        )

    def start_refused(self, code: str) -> None:
        self.stubs[0].add_client_error(
            "start_instances", code, expected_params={"InstanceIds": [INSTANCE]}
        )

    def ping(self, status: str, last: datetime | None = None) -> None:
        item: dict[str, Any] = {"InstanceId": INSTANCE, "PingStatus": status}
        if last is not None:
            item["LastPingDateTime"] = last
        self.stubs[1].add_response(
            "describe_instance_information",
            {"InstanceInformationList": [item]},
            {"Filters": [{"Key": "InstanceIds", "Values": [INSTANCE]}]},
        )

    def ping_unlisted(self) -> None:
        self.stubs[1].add_response(
            "describe_instance_information",
            {"InstanceInformationList": []},
            {"Filters": [{"Key": "InstanceIds", "Values": [INSTANCE]}]},
        )

    def ping_refused(self, code: str) -> None:
        self.stubs[1].add_client_error(
            "describe_instance_information",
            code,
            expected_params={"Filters": [{"Key": "InstanceIds", "Values": [INSTANCE]}]},
        )

    def stop_accepted(self, force: bool = False) -> None:
        self.stubs[0].add_response(
            "stop_instances",
            {"StoppingInstances": [{"InstanceId": INSTANCE}]},
            {"InstanceIds": [INSTANCE], "Force": force},
        )

    def stop_refused(self, code: str, force: bool = False) -> None:
        self.stubs[0].add_client_error(
            "stop_instances", code, expected_params={"InstanceIds": [INSTANCE], "Force": force}
        )

    def message(self) -> None:
        self.stubs[2].add_response(
            "publish",
            {"MessageId": "m-1"},
            {"TopicArn": TOPIC_ARN, "Message": ANY, "MessageAttributes": ANY},
        )

    def message_failed(self) -> None:
        self.stubs[2].add_client_error(
            "publish",
            "AuthorizationError",
            expected_params={"TopicArn": TOPIC_ARN, "Message": ANY, "MessageAttributes": ANY},
        )

    def alert(self) -> Alert | None:
        found = self.store.lifecycle.read()
        assert found is not None
        return found.alert

    def messages(self) -> list[str]:
        return [str(params["Message"]) for name, params in self.calls if name == "Publish"]

    def tick(self, now: datetime = NOW, source: str = "schedule") -> dict[str, Any]:
        self.calls.clear()
        self.recording = True
        try:
            found = tick(self.environ, Aws(self.ec2, self.ssm, self.sns), self.store, now, source)
        finally:
            self.recording = False
            self.history.extend(self.calls)
        for stub in self.stubs:
            stub.assert_no_pending_responses()
        return found

    def submit(self, key: str = "key-1") -> str:
        bundle = Bundle()
        content = bundle.store_in(self.store.inputs)
        manifest = self.store.inputs.manifest(content)
        index = self.store.inputs.index(content)
        return self.store.records.submit(index, manifest, key, OWNER, T0).run.run_id


@pytest.fixture
def rig(cloud_settings: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    monkeypatch.setattr(connection, "dynamodb_client", dynamodb_client)
    environ = {
        **cloud_settings,
        INSTANCE_PARAMETER: INSTANCE_NAME,
        LIMIT_PARAMETER: LIMIT_NAME,
        TOPIC: TOPIC_ARN,
    }
    store = open_store(environ)
    ec2, ssm, sns = bounded(_client("ec2")), bounded(_client("ssm")), bounded(_client("sns"))
    stubs = (Stubber(ec2), Stubber(ssm), Stubber(sns))
    made = Rig(store, environ, ec2, ssm, sns, stubs)
    for client in (ec2, ssm, sns, store.records.client, store.inputs.client):  # type: ignore[attr-defined]
        made.record(client)
    for stub in stubs:
        stub.activate()
    yield made
    for stub in stubs:
        stub.deactivate()
