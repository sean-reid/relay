"""A run carried to publishing in DynamoDB Local and S3, published with a token the function issues.

The function runs in this process over the same tables and bucket, the GitHub API is the fake
server, and the only stand-in is the Lambda service: a client whose invoke hands the payload to
the function and returns what it replies.
"""

import io
import json
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from fake_github import FakeGitHub, ManualClock, private_pem
from slice_support import Clock, scripted, submit_slice_to

import relay_publish.brokered as brokered
from relay_broker.broker import Broker
from relay_broker.sources import KeySource
from relay_controller.autopublish import AutoPublisher
from relay_controller.local import carry
from relay_controller.publisher import Done, Retry, Stuck
from relay_domain.events import Actor, ActorKind
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_publish.appconfig import NO_KEY, AppConfig
from relay_publish.brokered import NO_APP
from relay_publish.publish import PublishError, RefusedError
from relay_publish.requested import NOTE, Attempt, hidden_strings, publish_pending
from relay_publish.tokens import PERMISSIONS
from relay_store.backend import Backend
from relay_store.dynamo import DynamoRecords
from relay_store.repository_list import RepositoryList
from relay_store.s3 import S3Inputs
from repo_fixture import Repo

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
ASKED = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
LISTED = "OWNER/REPO"
UNLISTED = "OTHER/ELSEWHERE"
REPOSITORIES = "/relay/config/broker_repositories"


class Key:
    """An SSM client for the function's parameters, answering from memory."""

    def __init__(self, pem: bytes) -> None:
        self.values = {
            "/relay/secrets/github-app-id": "123456",
            "/relay/secrets/github-app-key": pem.decode(),
            REPOSITORIES: LISTED,
        }

    def get_parameter(self, Name: str, WithDecryption: bool = False) -> dict[str, Any]:  # noqa: N803
        if Name not in self.values:
            raise ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
        return {"Parameter": {"Value": self.values[Name]}}


class Lambda:
    """The Lambda service between the machine and the function: a payload in, a payload out."""

    def __init__(self, broker: Broker) -> None:
        self.broker = broker
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **call: Any) -> dict[str, Any]:
        self.calls.append(call)
        reply = self.broker.handle(json.loads(call["Payload"]))
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(reply).encode())}


class World:
    def __init__(self, cloud: Backend, repo: Repo, github: FakeGitHub, remote: Path) -> None:
        assert isinstance(cloud.records, DynamoRecords)
        assert isinstance(cloud.inputs, S3Inputs)
        self.cloud = cloud
        self.repo = repo
        self.github = github
        self.remote = remote
        self.pem = private_pem(github.key)
        self.ssm = Key(self.pem)
        self.lambda_service = Lambda(self.broker())

    def list_repositories(self, *names: str) -> None:
        self.ssm.values[REPOSITORIES] = ", ".join(names)

    def broker(self) -> Broker:
        records, inputs = self.cloud.records, self.cloud.inputs
        assert isinstance(records, DynamoRecords)
        assert isinstance(inputs, S3Inputs)
        return Broker(
            records,
            inputs.client,
            inputs.bucket,
            KeySource(self.ssm, "/relay/secrets/github-app-key", "/relay/secrets/github-app-id"),
            RepositoryList(self.ssm, REPOSITORIES),
            self.github.url,
            self.github.clock.wall,
        )

    def publishing(self, clock: Clock, repository: str = LISTED) -> RunRecord:
        """A run carried to publishing with its owner's request, its repository as given."""

        def name(run: dict[str, Any]) -> None:
            run["source"]["repository"] = repository

        cloud = self.cloud
        run_id = submit_slice_to(self.repo, cloud.records, cloud.inputs, manifest=name)
        run = carry(cloud.records, cloud.inputs, cloud.scratch, run_id, scripted(), clock)
        assert run.state is RunState.PUBLISHING
        assert run.repository == repository
        cloud.records.request_publish(run, OWNER, ASKED)
        return run

    def config(self) -> AppConfig:
        return AppConfig("", NO_KEY, self.github.url, "relay-github-token")

    def attempt(self, run: RunRecord, sessions: dict[str, Any], clock: Clock) -> Attempt:
        request = self.cloud.records.publish_request(run.run_id)
        assert request is not None
        config = self.config()
        invoke = brokered.lambda_invoker(config.function or "")
        return publish_pending(
            self.cloud,
            self.cloud.records.run(run.run_id),
            request,
            OWNER,
            str(self.remote),
            config=config,
            sessions=sessions,
            hidden=hidden_strings(self.cloud, config, str(self.remote)),
            note=NOTE,
            clock=clock,
            warn=lambda line: None,
            sleep=self.github.clock.sleep,
            invoke=invoke,
        )


@pytest.fixture
def world(
    cloud: Backend, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[World]:
    github = FakeGitHub(clock=ManualClock())
    github.installed.update({LISTED, UNLISTED})
    github.start()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    repo.git("push", "--quiet", str(remote), "HEAD:refs/heads/main")
    made = World(cloud, repo, github, remote)
    monkeypatch.setattr(brokered, "_client", lambda: made.lambda_service)
    yield made
    github.stop()


def test_a_run_waiting_to_publish_gets_one_pull_request_with_a_brokered_token(
    world: World, clock: Clock
) -> None:
    run = world.publishing(clock)
    attempt = world.attempt(run, {}, clock)
    assert attempt.problem is None, attempt.problem
    assert attempt.published is not None
    assert len(world.github.pulls) == 1
    assert world.cloud.records.run(run.run_id).state is RunState.COMPLETED_WITH_PR
    assert world.github.minted == [{"repositories": ["REPO"], "permissions": PERMISSIONS}]
    (call,) = world.lambda_service.calls
    assert call["Qualifier"] == "live"
    assert json.loads(call["Payload"]) == {"run_id": run.run_id}


def test_only_the_function_signs_in_as_the_app(world: World, clock: Clock) -> None:
    run = world.publishing(clock)
    world.attempt(run, {}, clock)
    calls = len(world.lambda_service.calls)
    lookups = [seen for seen in world.github.requests if seen.path.endswith("/installation")]
    assert len(lookups) == calls == 1
    pulls = [seen for seen in world.github.requests if "/pulls" in seen.path]
    assert pulls
    assert {seen.authorization for seen in pulls} == {f"Bearer {next(iter(world.github.valid))}"}


def test_a_run_naming_an_unlisted_repository_is_refused_and_stays_retryable(
    world: World, clock: Clock
) -> None:
    listed = world.publishing(clock)
    unlisted = world.publishing(clock, UNLISTED)
    sessions: dict[str, Any] = {}
    first = world.attempt(listed, sessions, clock)
    assert first.published is not None
    refused = world.attempt(unlisted, sessions, clock)
    assert refused.published is None
    assert refused.problem is not None
    assert f"Publishing to {UNLISTED} is not allowed yet" in refused.problem
    assert isinstance(refused.error, PublishError)
    assert not isinstance(refused.error, RefusedError)
    assert len(world.github.pulls) == 1
    assert world.cloud.records.run(unlisted.run_id).state is RunState.PUBLISHING
    request = world.cloud.records.publish_request(unlisted.run_id)
    assert request is not None
    assert request.problem == refused.problem
    assert unlisted.run_id in sessions

    world.list_repositories(LISTED, UNLISTED)
    world.github.clock.advance(1)
    retried = world.attempt(unlisted, sessions, clock)
    assert retried.problem is None, retried.problem
    assert len(world.github.pulls) == 2
    assert unlisted.run_id not in sessions


def test_the_controller_path_retries_a_refusal_and_then_publishes(
    world: World, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = world.publishing(clock, UNLISTED)
    monkeypatch.setenv("RELAY_GITHUB_TOKEN_FUNCTION", "relay-github-token")
    monkeypatch.setenv("RELAY_GITHUB_API", world.github.url)
    monkeypatch.delenv("RELAY_GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("RELAY_GITHUB_APP_KEY_FILE", raising=False)
    publisher = AutoPublisher(world.cloud, clock, world.github.clock.sleep, str(world.remote))
    request = world.cloud.records.publish_request(run.run_id)
    assert request is not None
    outcome = publisher.publish(world.cloud.records.run(run.run_id), request)
    assert isinstance(outcome, Retry)
    assert "is not allowed yet" in outcome.problem
    world.list_repositories(UNLISTED)
    world.github.clock.advance(1)
    failed = world.cloud.records.publish_request(run.run_id)
    assert failed is not None
    assert failed.problem is not None
    done = publisher.publish(world.cloud.records.run(run.run_id), failed)
    assert isinstance(done, Done)
    publisher.close()
    assert len(world.github.pulls) == 1


def test_one_invoke_serves_every_github_call_of_a_publish(world: World, clock: Clock) -> None:
    run = world.publishing(clock)
    world.attempt(run, {}, clock)
    assert len(world.lambda_service.calls) == 1
    pulls = [seen for seen in world.github.requests if "/pulls" in seen.path]
    assert len(pulls) > 1
    assert len({seen.authorization for seen in pulls}) == 1


def test_a_machine_with_no_app_is_stopped_with_a_plain_message(
    world: World, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = world.publishing(clock)
    del world.ssm.values["/relay/secrets/github-app-key"]
    del world.ssm.values["/relay/secrets/github-app-id"]
    monkeypatch.setenv("RELAY_GITHUB_TOKEN_FUNCTION", "relay-github-token")
    monkeypatch.setenv("RELAY_GITHUB_API", world.github.url)
    monkeypatch.delenv("RELAY_GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("RELAY_GITHUB_APP_KEY_FILE", raising=False)
    publisher = AutoPublisher(world.cloud, clock, world.github.clock.sleep, str(world.remote))
    request = world.cloud.records.publish_request(run.run_id)
    assert request is not None
    outcome = publisher.publish(world.cloud.records.run(run.run_id), request)
    publisher.close()
    assert isinstance(outcome, Stuck)
    assert outcome.problem == NO_APP
    recorded = world.cloud.records.publish_request(run.run_id)
    assert recorded is not None
    assert recorded.problem == outcome.problem
    assert world.github.requests == []
