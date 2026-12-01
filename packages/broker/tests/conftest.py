import json
import logging
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from cryptography.hazmat.primitives.asymmetric import rsa
from fake_github import APP_ID, FakeGitHub, ManualClock, private_pem

from bundle_fixture import Bundle
from cloud_fixtures import dynamo as dynamo
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from records_fixture import CONTROLLER, OWNER, T0, submit_run
from relay_broker.broker import Broker
from relay_broker.sources import KeySource
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.dynamo import DynamoRecords
from relay_store.s3 import S3Inputs

KEY_PARAMETER = "/relay/secrets/github-app-key"
ID_PARAMETER = "/relay/secrets/github-app-id"


@pytest.fixture(scope="session")
def app_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def github(app_key: rsa.RSAPrivateKey) -> Iterator[FakeGitHub]:
    fake = FakeGitHub(app_key, ManualClock())
    fake.installed.add(World.repository)
    fake.start()
    yield fake
    fake.stop()


class World:
    """DynamoDB Local, the S3 server and the fake GitHub, with a broker over them."""

    repository = "OWNER/REPO"
    no_such_run = "ffff0000-9999"

    def __init__(
        self, records: DynamoRecords, inputs: S3Inputs, github: FakeGitHub, key_pem: bytes
    ) -> None:
        self.records = records
        self.inputs = inputs
        self.github = github
        self.key_pem = key_pem
        self.bundle = Bundle()
        self.revision = self.bundle.store_in(inputs)
        self.stubber = self.ssm()
        self.allowed = frozenset({self.repository})
        self.broker = self.make_broker(self.stubber)

    def ssm(self, failing: bool = False) -> Stubber:
        """An SSM client that answers only for the two parameters, in the order they are read."""
        client = boto3.session.Session().client(
            "ssm", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test"
        )
        stubber = Stubber(client)
        if failing:
            stubber.add_client_error(
                "get_parameter",
                "AccessDeniedException",
                expected_params={"Name": ID_PARAMETER, "WithDecryption": True},
            )
        else:
            for name, value in ((ID_PARAMETER, APP_ID), (KEY_PARAMETER, self.key_pem.decode())):
                stubber.add_response(
                    "get_parameter",
                    {"Parameter": {"Name": name, "Value": value, "Type": "SecureString"}},
                    {"Name": name, "WithDecryption": True},
                )
        stubber.activate()
        return stubber

    def make_broker(self, stubber: Stubber, allowed: frozenset[str] | None = None) -> Broker:
        return Broker(
            self.records,
            self.inputs.client,
            self.inputs.bucket,
            KeySource(stubber.client, KEY_PARAMETER, ID_PARAMETER),
            self.allowed if allowed is None else allowed,
            self.github.url,
            self.github.clock.wall,
        )

    def ask(self, run_id: str) -> dict[str, str]:
        return self.broker.handle({"run_id": run_id})

    def queued(self, key: str = "queued") -> RunRecord:
        return self.records.run(submit_run(self.records, self.bundle, key, T0))

    def publishing(self, key: str = "key-1", request: bool = True) -> RunRecord:
        """A run in publishing, with the owner's request to publish it."""
        run = self.queued(key)
        for number, target in enumerate(
            (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING)
        ):
            run = self.records.advance(
                run, target, actor=CONTROLLER, at=T0 + timedelta(minutes=number), rationale="x"
            )
        if request:
            self.records.request_publish(run, OWNER, T0 + timedelta(hours=1))
        return run

    def move(self, run: RunRecord, *targets: RunState) -> RunRecord:
        for target in targets:
            run = self.records.advance(
                run, target, actor=CONTROLLER, at=T0 + timedelta(days=1), rationale="x"
            )
        return run

    def manifest_key(self, run: RunRecord) -> str:
        return f"inputs/{run.input_revision}/manifest.json"

    def kept_manifest(self, run: RunRecord) -> dict[str, Any]:
        body = self.inputs.client.get_object(Bucket=self.inputs.bucket, Key=self.manifest_key(run))[
            "Body"
        ]
        held: dict[str, Any] = json.loads(body.read())
        return held

    def keep_manifest(self, run: RunRecord, body: bytes) -> None:
        self.inputs.client.put_object(
            Bucket=self.inputs.bucket, Key=self.manifest_key(run), Body=body
        )

    def secrets(self) -> list[str]:
        """Every string that must never appear in a log record or a reply."""
        pem = self.key_pem.decode()
        lines = [line for line in pem.splitlines() if line and "PRIVATE KEY" not in line]
        return [pem.strip(), *lines, *self.github.valid]

    def jwts(self) -> list[str]:
        return [seen.authorization.removeprefix("Bearer ") for seen in self.github.requests]


@pytest.fixture
def world(
    dynamo: DynamoRecords, s3: S3Inputs, github: FakeGitHub, app_key: rsa.RSAPrivateKey
) -> Iterator[World]:
    made = World(dynamo, s3, github, private_pem(app_key))
    yield made
    made.stubber.deactivate()


@pytest.fixture
def said(caplog: pytest.LogCaptureFixture) -> Callable[[], str]:
    """Each log record so far as text: its message, its arguments, and every field on it."""
    caplog.set_level(logging.DEBUG)
    standard = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}

    def everything() -> str:
        lines = []
        for record in caplog.records:
            extras = {k: v for k, v in record.__dict__.items() if k not in standard}
            lines.append(f"{record.name} {record.getMessage()} {extras}")
        return "\n".join(lines) + caplog.text

    return everything
