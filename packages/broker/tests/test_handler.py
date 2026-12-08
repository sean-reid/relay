import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from fake_github import Reply

from relay_broker import handler
from relay_broker.decide import HOURLY_LIMIT, PER_RUN_SECONDS, WINDOW_SECONDS
from relay_domain.states import RunState
from relay_publish.tokens import PERMISSIONS
from relay_store.dynamo_broker import BrokerCounters, Slot
from relay_store.errors import StoreUnavailableError

World = Any
RECORD_FIELDS = {"run_id", "repository", "decision", "reason", "status", "error"}


def test_a_waiting_run_gets_a_token_for_its_repository_alone(world: World) -> None:
    run = world.publishing()
    reply = world.ask(run.run_id)
    assert set(reply) == {"token", "expires_at", "repository"}
    assert reply["repository"] == world.repository
    assert reply["token"] in world.github.valid
    assert reply["expires_at"].endswith("Z")
    assert world.github.minted == [{"repositories": ["REPO"], "permissions": PERMISSIONS}]
    assert PERMISSIONS == {"contents": "write", "pull_requests": "write"}
    asked = [(seen.method, seen.path) for seen in world.github.requests]
    assert asked[0] == ("GET", "/repos/OWNER/REPO/installation")
    assert len(asked) == 2


def test_the_key_is_read_from_ssm_once_for_the_life_of_the_function(world: World) -> None:
    run = world.publishing()
    world.ask(run.run_id)
    world.github.clock.advance(PER_RUN_SECONDS + 1)
    world.ask(run.run_id)
    assert len(world.github.minted) == 2
    assert world.ssm.reads_of("/relay/secrets/github-app-key") == 1
    assert world.ssm.reads_of("/relay/secrets/github-app-id") == 1
    assert world.ssm.reads_of("/relay/config/broker_repositories") == 2


def test_a_second_request_within_ten_minutes_is_refused_and_a_later_one_allowed(
    world: World,
) -> None:
    run = world.publishing()
    assert "token" in world.ask(run.run_id)
    world.github.clock.advance(PER_RUN_SECONDS - 1)
    assert world.ask(run.run_id) == {"refused": "run_limit"}
    assert len(world.github.minted) == 1
    world.github.clock.advance(1)
    assert "token" in world.ask(run.run_id)
    assert len(world.github.minted) == 2


def test_the_hour_is_shared_by_every_run(world: World) -> None:
    run = world.publishing()
    counters = BrokerCounters(world.records)
    now = int(world.github.clock.wall())
    for number in range(HOURLY_LIMIT):
        taken = counters.reserve(f"filler-{number}", now, PER_RUN_SECONDS, HOURLY_LIMIT, 3600)
        assert isinstance(taken, Slot)
    assert world.ask(run.run_id) == {"refused": "hourly_limit"}
    assert world.github.minted == []
    world.github.clock.advance(WINDOW_SECONDS + 1)
    assert "token" in world.ask(run.run_id)


def test_a_refused_request_leaves_the_counters_alone(world: World) -> None:
    world.list_repositories("other/name")
    run = world.publishing()
    assert world.ask(run.run_id) == {"refused": "repository_not_listed"}
    assert world.ask(world.no_such_run) == {"refused": "no_run"}
    counters = BrokerCounters(world.records).read(run.run_id)
    assert (counters.run_at, counters.stamps) == (None, ())
    world.list_repositories("OWNER/REPO")
    assert "token" in world.ask(run.run_id)


def test_every_refusal_the_records_can_cause(world: World) -> None:
    queued = world.queued()
    assert queued.state is RunState.QUEUED
    assert world.ask(world.no_such_run) == {"refused": "no_run"}
    assert world.ask(queued.run_id) == {"refused": "wrong_state"}
    unasked = world.publishing("unasked", request=False)
    assert world.ask(unasked.run_id) == {"refused": "no_request"}
    stale = world.publishing("stale")
    world.move(stale, RunState.VERIFYING, RunState.PUBLISHING)
    assert world.ask(stale.run_id) == {"refused": "stale_request"}
    assert world.github.minted == []


def test_a_failed_request_for_the_current_version_still_gets_a_token(world: World) -> None:
    run = world.publishing()
    request = world.records.publish_request(run.run_id)
    assert request is not None
    world.records.fail_publish(request, "Git push failed.", datetime(2026, 11, 26, tzinfo=UTC))
    failed = world.records.publish_request(run.run_id)
    assert failed is not None
    assert failed.problem == "Git push failed."
    assert "token" in world.ask(run.run_id)


def test_a_manifest_that_does_not_hash_to_the_runs_is_refused(world: World) -> None:
    run = world.publishing()
    held = world.kept_manifest(run)
    held["budget"]["total_usd"] = "999.00"
    world.keep_manifest(run, json.dumps(held).encode())
    assert world.ask(run.run_id) == {"refused": "manifest_hash"}


def test_a_manifest_that_is_not_one_or_is_gone_is_refused(world: World) -> None:
    run = world.publishing()
    world.keep_manifest(run, b"{}")
    assert world.ask(run.run_id) == {"refused": "manifest_hash"}
    world.inputs.client.delete_object(Bucket=world.inputs.bucket, Key=world.manifest_key(run))
    assert world.ask(run.run_id) == {"refused": "manifest_hash"}


def test_a_bucket_that_cannot_be_read_is_a_refusal_not_an_error(world: World) -> None:
    run = world.publishing()
    broken = world.make_broker()
    broken._bucket = "a-bucket-that-does-not-exist"
    assert broken.handle({"run_id": run.run_id}) == {"refused": "store_unreadable"}


def test_a_damaged_counter_is_a_refusal_and_never_a_token(world: World) -> None:
    run = world.publishing()
    world.records.client.put_item(
        TableName=world.records.table_name,
        Item={"pk": {"S": "BROKER"}, "sk": {"S": "HOURLY"}, "stamps": {"S": "damaged"}},
    )
    assert world.ask(run.run_id) == {"refused": "counter_unreadable"}
    assert world.github.minted == []


def test_an_unexpected_error_is_a_fixed_refusal_that_repeats_none_of_its_text(
    world: World, monkeypatch: pytest.MonkeyPatch, said: Callable[[], str]
) -> None:
    run = world.publishing()

    def broken(*args: Any) -> Any:
        raise RuntimeError("ghs_leaked_into_an_error")

    monkeypatch.setattr(world.records, "publish_request", broken)
    assert world.ask(run.run_id) == {"refused": "internal_error"}
    assert "ghs_leaked_into_an_error" not in said()
    assert world.github.requests == []


def test_a_store_that_cannot_be_read_is_a_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = world.publishing()

    def down(*args: Any) -> Any:
        raise StoreUnavailableError("the table could not be read")

    monkeypatch.setattr(world.records, "run", down)
    assert world.ask(run.run_id) == {"refused": "store_unreadable"}


@pytest.mark.parametrize(
    "event",
    [None, {}, [], "x", {"run_id": 5}, {"run_id": ""}, {"run_id": "../../x"}, {"run_id": "a b"}],
)
def test_a_request_that_does_not_name_a_run_is_refused_unread(world: World, event: Any) -> None:
    assert world.broker.handle(event) == {"refused": "bad_request"}
    assert world.github.requests == []


def test_a_key_that_cannot_be_read_is_a_refusal(world: World) -> None:
    run = world.publishing()
    world.ssm.failing.add("/relay/secrets/github-app-id")
    assert world.ask(run.run_id) == {"refused": "key_unreadable"}
    assert world.github.requests == []


def test_parameters_that_do_not_exist_are_the_refusal_no_app_and_cost_no_slot(
    world: World,
) -> None:
    run = world.publishing()
    world.ssm.missing.update({"/relay/secrets/github-app-id", "/relay/secrets/github-app-key"})
    assert world.ask(run.run_id) == {"refused": "no_app"}
    assert world.github.requests == []
    counters = BrokerCounters(world.records).read(run.run_id)
    assert (counters.run_at, counters.stamps) == (0, ())


@pytest.mark.parametrize("gone", ["/relay/secrets/github-app-id", "/relay/secrets/github-app-key"])
def test_a_half_stored_pair_is_key_unreadable_and_not_no_app(world: World, gone: str) -> None:
    run = world.publishing()
    world.ssm.missing.add(gone)
    assert world.ask(run.run_id) == {"refused": "key_unreadable"}
    assert world.github.requests == []


def test_a_repository_without_the_app_is_a_refusal_with_no_token(world: World) -> None:
    run = world.publishing()
    world.github.installed.discard(world.repository)
    assert world.ask(run.run_id) == {"refused": "mint_failed"}


def test_nothing_secret_is_logged_or_replied_on_any_path(
    world: World, said: Callable[[], str]
) -> None:
    replies: list[dict[str, str]] = []
    run = world.publishing()
    other = world.publishing("other")
    replies.append(world.ask(run.run_id))
    replies.append(world.ask(run.run_id))
    replies.append(world.ask(world.no_such_run))
    replies.append(world.broker.handle({"run_id": "bad id"}))
    world.github.script(Reply(500, "boom"))
    replies.append(world.ask(other.run_id))
    world.github.installed.discard(world.repository)
    world.github.clock.advance(PER_RUN_SECONDS + 1)
    replies.append(world.ask(run.run_id))
    replies.append(world.ask(other.run_id))
    assert any("token" in reply for reply in replies)
    assert [r for r in replies if r.get("refused") == "mint_failed"]
    text = said()
    assert world.github.authorizations
    for secret in world.secrets():
        assert secret not in text
        assert all(secret not in json.dumps(r) for r in replies if "token" not in r)
    for jwt in world.jwts():
        assert jwt not in text
        assert all(jwt not in json.dumps(r) for r in replies)


def test_one_line_is_logged_for_each_decision_with_only_the_named_fields(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="relay_broker")
    run = world.publishing()
    world.ask(run.run_id)
    world.ask(run.run_id)
    world.ask(world.no_such_run)
    fields = [
        {k: v for k, v in record.__dict__.items() if k in RECORD_FIELDS}
        for record in caplog.records
        if record.name == "relay_broker"
    ]
    repository = world.repository
    assert fields == [
        {"run_id": run.run_id, "repository": repository, "decision": "allowed"},
        {
            "run_id": run.run_id,
            "repository": repository,
            "decision": "refused",
            "reason": "run_limit",
        },
        {
            "run_id": world.no_such_run,
            "repository": None,
            "decision": "refused",
            "reason": "no_run",
        },
    ]


def test_a_failure_of_the_call_to_github_is_logged_by_status_alone(
    world: World, caplog: pytest.LogCaptureFixture, said: Callable[[], str]
) -> None:
    caplog.set_level("INFO", logger="relay_broker")
    run = world.publishing()
    world.github.script(Reply(503, "unavailable"))
    assert world.ask(run.run_id) == {"refused": "mint_failed"}
    (record,) = [r for r in caplog.records if r.name == "relay_broker"]
    assert record.__dict__["status"] == 503
    assert "unavailable" not in said()


def test_an_edit_of_the_list_between_two_requests_changes_the_decision(world: World) -> None:
    run = world.publishing()
    other = world.publishing("other")
    assert "token" in world.ask(run.run_id)
    world.list_repositories("somebody/else")
    assert world.ask(other.run_id) == {"refused": "repository_not_listed"}
    world.list_repositories(" somebody/else , OWNER/REPO ")
    assert "token" in world.ask(other.run_id)


@pytest.mark.parametrize(
    "text", ["", " , ,", ",", "OWNER", "OWNER/", "a b/c", "../x", "OWNER/REPO/x"]
)
def test_a_list_with_nothing_usable_refuses_everything(world: World, text: str) -> None:
    run = world.publishing()
    world.list_repositories(text)
    assert world.ask(run.run_id) == {"refused": "repository_not_listed"}
    assert world.github.minted == []


def test_a_missing_list_refuses_everything(world: World) -> None:
    run = world.publishing()
    world.ssm.missing.add("/relay/config/broker_repositories")
    assert world.ask(run.run_id) == {"refused": "repository_not_listed"}


def test_a_list_that_cannot_be_read_refuses_with_its_own_reason(world: World) -> None:
    run = world.publishing()
    world.ssm.failing.add("/relay/config/broker_repositories")
    assert world.ask(run.run_id) == {"refused": "repositories_unreadable"}
    assert world.github.minted == []
    world.ssm.failing.clear()
    assert "token" in world.ask(run.run_id)


def test_a_malformed_entry_is_ignored_and_reported_by_position_alone(
    world: World, caplog: pytest.LogCaptureFixture, said: Callable[[], str]
) -> None:
    caplog.set_level("INFO", logger="relay_broker")
    run = world.publishing()
    world.list_repositories("not a repository,OWNER/REPO,secret-looking-entry")
    assert "token" in world.ask(run.run_id)
    ignored = [r for r in caplog.records if r.getMessage() == "repository list entries ignored"]
    assert [r.__dict__["positions"] for r in ignored] == [[0, 2]]
    assert "secret-looking-entry" not in said()
    assert "not a repository" not in said()


def test_the_environment_builds_the_function_that_answers(
    world: World, monkeypatch: pytest.MonkeyPatch, dynamodb_endpoint: str, s3_endpoint: str
) -> None:
    run = world.publishing()
    monkeypatch.setattr(handler, "dynamodb_client", lambda endpoint: world.records.client)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "relay-test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "relay-test-secret")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    environment = {
        "RELAY_TABLE_NAME": world.records.table_name,
        "RELAY_INPUTS_BUCKET": world.inputs.bucket,
        "RELAY_BROKER_REPOSITORIES_PARAMETER": "/relay/config/broker_repositories",
        "RELAY_GITHUB_APP_KEY_PARAMETER": "/relay/secrets/github-app-key",
        "RELAY_GITHUB_APP_ID_PARAMETER": "/relay/secrets/github-app-id",
        "RELAY_GITHUB_API": world.github.url,
        "RELAY_AWS_ENDPOINT_DYNAMODB": dynamodb_endpoint,
        "RELAY_AWS_ENDPOINT_S3": s3_endpoint,
    }
    built = handler.build(environment, world.ssm_client)
    built._clock = world.github.clock.wall
    monkeypatch.setattr(handler, "_broker", built)
    reply = handler.handle({"run_id": run.run_id}, None)
    assert reply["repository"] == world.repository


def failing_mint(world: World) -> None:
    world.github.script(Reply(503, "unavailable"))


def test_a_failed_mint_gives_its_slot_back_so_the_retry_is_not_refused(world: World) -> None:
    run = world.publishing()
    failing_mint(world)
    assert world.ask(run.run_id) == {"refused": "mint_failed"}
    counters = BrokerCounters(world.records).read(run.run_id)
    assert (counters.run_at, counters.stamps) == (0, ())
    assert "token" in world.ask(run.run_id)
    assert len(BrokerCounters(world.records).read(run.run_id).stamps) == 1


def test_twice_the_hourly_limit_of_failed_mints_does_not_exhaust_the_hour(world: World) -> None:
    run = world.publishing()
    world.github.installed.discard(world.repository)
    for _ in range(2 * HOURLY_LIMIT):
        assert world.ask(run.run_id) == {"refused": "mint_failed"}
    assert BrokerCounters(world.records).read(run.run_id).stamps == ()
    world.github.installed.add(world.repository)
    assert "token" in world.ask(run.run_id)


def test_a_key_that_cannot_be_read_gives_its_slot_back_too(world: World) -> None:
    run = world.publishing()
    world.ssm.failing.add("/relay/secrets/github-app-key")
    assert world.ask(run.run_id) == {"refused": "key_unreadable"}
    assert BrokerCounters(world.records).read(run.run_id).stamps == ()


def test_a_slot_that_cannot_be_given_back_is_logged_and_stays_spent(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="relay_broker")
    run = world.publishing()
    failing_mint(world)
    real = world.records.client.put_item

    def refuse_restores(**options: Any) -> Any:
        if options["ConditionExpression"] == "#at = :mine":
            raise StoreUnavailableError("down")
        return real(**options)

    monkeypatch.setattr(world.records.client, "put_item", refuse_restores)
    assert world.ask(run.run_id) == {"refused": "mint_failed"}
    monkeypatch.undo()
    kept = [r for r in caplog.records if r.__dict__.get("decision") == "kept"]
    assert [r.__dict__["reason"] for r in kept] == ["give_back_failed"]
    assert world.ask(run.run_id) == {"refused": "run_limit"}


def test_a_counter_written_in_the_future_does_not_lock_the_run_or_the_hour(world: World) -> None:
    run = world.publishing()
    far = {"N": str(int(world.github.clock.wall()) + 10**7)}
    world.records.client.put_item(
        TableName=world.records.table_name,
        Item={"pk": {"S": "BROKER"}, "sk": {"S": "HOURLY"}, "stamps": {"L": [far] * 100}},
    )
    world.records.client.put_item(
        TableName=world.records.table_name,
        Item={"pk": {"S": "BROKER"}, "sk": {"S": f"RUN#{run.run_id}"}, "at": far},
    )
    assert "token" in world.ask(run.run_id)


def stubbed_s3(status: int, code: str) -> Any:
    client = boto3.session.Session().client(
        "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y"
    )
    stubber = Stubber(client)
    stubber.add_client_error("get_object", service_error_code=code, http_status_code=status)
    stubber.activate()
    return client


def test_a_missing_manifest_that_s3_answers_with_403_is_a_missing_manifest(world: World) -> None:
    run = world.publishing()
    broker = world.make_broker(stubbed_s3(403, "AccessDenied"))
    assert broker.handle({"run_id": run.run_id}) == {"refused": "manifest_hash"}


@pytest.mark.parametrize(("status", "code"), [(500, "InternalError"), (503, "SlowDown")])
def test_any_other_s3_error_is_the_store_being_unreadable(
    world: World, status: int, code: str
) -> None:
    run = world.publishing()
    broker = world.make_broker(stubbed_s3(status, code))
    assert broker.handle({"run_id": run.run_id}) == {"refused": "store_unreadable"}


def test_the_root_logger_is_held_at_warning_and_only_the_broker_speaks(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    assert logging.getLogger().level == logging.WARNING
    run = world.publishing()
    other = world.publishing("other")
    caplog.set_level("DEBUG")
    world.ask(run.run_id)
    world.ask(run.run_id)
    world.ask(world.no_such_run)
    world.github.installed.discard(world.repository)
    world.ask(other.run_id)
    assert {record.name for record in caplog.records} <= {"relay_broker"}
