import json
import logging
import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import boto3
import pytest
from botocore.config import Config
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
from relay_store.repository_list import RepositoryList
from relay_store.s3 import S3Inputs

KEY_PARAMETER = "/relay/secrets/github-app-key"
ID_PARAMETER = "/relay/secrets/github-app-id"
REPOSITORIES_PARAMETER = "/relay/config/broker_repositories"


class SsmServer:
    """A local server that answers GetParameter in SSM's wire format, so the real client and
    its response parsing run. Parameters can be edited, made missing, or made to fail."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)
        self.missing: set[str] = set()
        self.failing: set[str] = set()
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                name = body["Name"]
                payload: dict[str, Any]
                if name in outer.failing:
                    status, payload = 400, {"__type": "AccessDeniedException", "Message": "no"}
                elif name in outer.missing or name not in outer.values:
                    status, payload = 400, {"__type": "ParameterNotFound", "Message": "no"}
                else:
                    status = 200
                    payload = {
                        "Parameter": {
                            "Name": name,
                            "Type": "String",
                            "Value": outer.values[name],
                            "Version": 1,
                        }
                    }
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/x-amz-json-1.1")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def client(self) -> Any:
        return boto3.session.Session().client(
            "ssm",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
            endpoint_url=f"http://127.0.0.1:{self.server.server_address[1]}",
            config=Config(retries={"total_max_attempts": 1}),
        )

    def reads_of(self, name: str) -> int:
        return sum(1 for request in self.requests if request["Name"] == name)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope="session")
def app_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def ssm_server(app_key: rsa.RSAPrivateKey) -> Iterator[SsmServer]:
    server = SsmServer(
        {
            ID_PARAMETER: APP_ID,
            KEY_PARAMETER: private_pem(app_key).decode(),
            REPOSITORIES_PARAMETER: World.repository,
        }
    )
    yield server
    server.stop()


@pytest.fixture
def github(app_key: rsa.RSAPrivateKey) -> Iterator[FakeGitHub]:
    fake = FakeGitHub(app_key, ManualClock())
    fake.installed.add(World.repository)
    fake.start()
    yield fake
    fake.stop()


class World:
    """DynamoDB Local, the S3 server, SSM and the fake GitHub, with a broker over them."""

    repository = "OWNER/REPO"
    no_such_run = "ffff0000-9999"

    def __init__(
        self,
        records: DynamoRecords,
        inputs: S3Inputs,
        github: FakeGitHub,
        ssm: SsmServer,
        key_pem: bytes,
    ) -> None:
        self.records = records
        self.inputs = inputs
        self.github = github
        self.ssm = ssm
        self.ssm_client = ssm.client()
        self.key_pem = key_pem
        self.bundle = Bundle()
        self.revision = self.bundle.store_in(inputs)
        self.broker = self.make_broker()

    def make_broker(self, s3: Any = None) -> Broker:
        return Broker(
            self.records,
            s3 or self.inputs.client,
            self.inputs.bucket,
            KeySource(self.ssm_client, KEY_PARAMETER, ID_PARAMETER),
            RepositoryList(self.ssm_client, REPOSITORIES_PARAMETER),
            self.github.url,
            self.github.clock.wall,
        )

    def list_repositories(self, text: str) -> None:
        self.ssm.values[REPOSITORIES_PARAMETER] = text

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
    dynamo: DynamoRecords,
    s3: S3Inputs,
    github: FakeGitHub,
    ssm_server: SsmServer,
    app_key: rsa.RSAPrivateKey,
) -> World:
    return World(dynamo, s3, github, ssm_server, private_pem(app_key))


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
