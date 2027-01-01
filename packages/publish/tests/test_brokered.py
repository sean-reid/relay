import io
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from fake_github import TOKEN, FakeGitHub

from relay_domain.publishing import awaits_owner
from relay_publish.appconfig import NO_KEY, AppConfig, configuration
from relay_publish.brokered import BrokeredTokens, lambda_invoker
from relay_publish.github_app import AppSession
from relay_publish.publish import PublishError, RefusedError
from relay_publish.requested import hidden_strings
from relay_publish.tokens import REFRESH_MARGIN_SECONDS
from relay_store.backend import file_backend

REPOSITORY = "owner/name"
RUN_ID = "abcd1234-0001"
START = 1_800_000_000.0


class Broker:
    """A stand-in for the function's reply, counting the calls made."""

    def __init__(
        self, lifetime: float = 3600.0, clock: Callable[[], float] = lambda: START
    ) -> None:
        self.calls: list[str] = []
        self.lifetime = lifetime
        self.clock = clock
        self.reply: Mapping[str, Any] | None = None

    def __call__(self, run_id: str) -> Mapping[str, Any]:
        self.calls.append(run_id)
        if self.reply is not None:
            return self.reply
        expires = datetime.fromtimestamp(self.clock() + self.lifetime, UTC)
        return {
            "token": f"token-{len(self.calls)}",
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repository": REPOSITORY,
        }


class Time:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


def tokens(broker: Broker, time: Time) -> BrokeredTokens:
    broker.clock = time
    return BrokeredTokens(RUN_ID, REPOSITORY, broker, wall=time)


def test_the_run_id_goes_to_the_function_and_the_token_is_returned() -> None:
    broker, time = Broker(), Time()
    assert tokens(broker, time).current() == "token-1"
    assert broker.calls == [RUN_ID]


def test_a_token_is_kept_until_five_minutes_before_it_expires() -> None:
    broker, time = Broker(), Time()
    held = tokens(broker, time)
    held.current()
    time.now = START + 3600 - REFRESH_MARGIN_SECONDS - 1
    assert held.current() == "token-1"
    time.now += 2
    assert held.current() == "token-2"
    assert len(broker.calls) == 2


def test_reject_drops_the_token_and_the_next_one_is_new() -> None:
    broker, time = Broker(), Time()
    held = tokens(broker, time)
    first = held.current()
    assert held.reject(first) is True
    assert held.current() == "token-2"


def test_reject_of_a_token_it_does_not_hold_changes_nothing() -> None:
    broker, time = Broker(), Time()
    held = tokens(broker, time)
    held.current()
    assert held.reject("another") is False
    assert held.current() == "token-1"
    assert len(broker.calls) == 1


def test_a_refusal_is_a_publish_failure_that_names_the_reason_and_holds_nothing() -> None:
    broker, time = Broker(), Time()
    held = tokens(broker, time)
    broker.reply = {"refused": "hourly_limit"}
    with pytest.raises(PublishError, match=r"refused a token \(hourly_limit\)") as raised:
        held.current()
    assert type(raised.value) is PublishError
    broker.reply = None
    assert held.current() == "token-2"


def test_no_app_is_refused_with_a_plain_message_that_names_the_parameters() -> None:
    broker, time = Broker(), Time()
    broker.reply = {"refused": "no_app"}
    with pytest.raises(RefusedError) as raised:
        tokens(broker, time).current()
    assert str(raised.value) == (
        "No GitHub App is set up, so this run can't be published. Run `relay cloud up` to "
        "set one up, or store its id and key in /relay/secrets/github-app-id and "
        "/relay/secrets/github-app-key. From a clone, put uv run first. relay waits for "
        "Try again."
    )


def test_an_unlisted_repository_is_named_in_a_plain_message_that_waits_for_the_owner() -> None:
    broker, time = Broker(), Time()
    broker.reply = {"refused": "repository_not_listed"}
    with pytest.raises(RefusedError) as raised:
        tokens(broker, time).current()
    assert str(raised.value) == (
        "Publishing to owner/name is not allowed. Install the App, run "
        "`relay cloud up --github-allow NAME` (own stack: cloud finish; clone: uv run). "
        "relay waits for Try again."
    )


def test_a_handoff_naming_another_repository_says_to_cancel_and_hand_off_again() -> None:
    from relay_publish.scrub import sentence

    broker, time = Broker(), Time()
    broker.reply = {"refused": "manifest_repository"}
    with pytest.raises(RefusedError) as raised:
        tokens(broker, time).current()
    assert sentence(raised.value) == (
        "This run can't be published: its stored handoff names another repository. "
        "Cancel it and hand off again."
    )
    assert awaits_owner(str(raised.value))


@pytest.mark.parametrize("reason", ["no_app", "repository_not_listed", "manifest_repository"])
def test_a_refusal_no_wait_changes_says_it_waits_for_the_owner(reason: str) -> None:
    broker, time = Broker(), Time()
    broker.reply = {"refused": reason}
    with pytest.raises(RefusedError) as raised:
        tokens(broker, time).current()
    assert awaits_owner(str(raised.value))


@pytest.mark.parametrize(
    "reason",
    [
        "bad_request",
        "no_run",
        "wrong_state",
        "no_request",
        "stale_request",
        "manifest_hash",
        "repositories_unreadable",
        "counter_unreadable",
        "run_limit",
        "hourly_limit",
        "store_unreadable",
        "key_unreadable",
        "mint_failed",
        "internal_error",
    ],
)
def test_every_other_refusal_is_tried_again(reason: str) -> None:
    broker, time = Broker(), Time()
    broker.reply = {"refused": reason}
    with pytest.raises(PublishError) as raised:
        tokens(broker, time).current()
    assert type(raised.value) is PublishError
    assert not awaits_owner(str(raised.value))


@pytest.mark.parametrize("reason", ["no_app", "repository_not_listed"])
def test_the_recorded_sentence_keeps_the_names_and_fits_with_the_longest_repository(
    reason: str,
) -> None:
    from relay_publish.scrub import sentence

    longest = "o" * 39 + "/" + "r" * 100
    broker, time = Broker(), Time()
    broker.reply = {"refused": reason}
    broker.clock = time
    held = BrokeredTokens(RUN_ID, longest, broker, wall=time)
    with pytest.raises(PublishError) as raised:
        held.current()
    recorded = sentence(raised.value)
    assert recorded == str(raised.value)
    assert len(recorded) <= 300
    assert awaits_owner(recorded)
    assert ("/relay/secrets/github-app-id" in recorded) or ("--github-allow" in recorded)


def test_a_reason_that_is_not_a_plain_word_is_not_repeated() -> None:
    broker, time = Broker(), Time()
    broker.reply = {"refused": "ghs_secret token=abc\nnext line"}
    with pytest.raises(PublishError, match=r"\(unknown\)") as raised:
        tokens(broker, time).current()
    assert "ghs_secret" not in str(raised.value)


def test_a_token_for_another_repository_is_not_used() -> None:
    broker, time = Broker(), Time()
    broker.reply = {
        "token": "t",
        "expires_at": "2099-01-01T00:00:00Z",
        "repository": "owner/other",
    }
    held = tokens(broker, time)
    with pytest.raises(PublishError, match="different repository"):
        held.current()
    broker.reply = None
    assert held.current() == "token-2"


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"token": "", "expires_at": "2099-01-01T00:00:00Z", "repository": REPOSITORY},
        {"token": 5, "expires_at": "2099-01-01T00:00:00Z", "repository": REPOSITORY},
        {"token": "t", "repository": REPOSITORY},
        {"token": "t", "expires_at": "soon", "repository": REPOSITORY},
        {"token": "t", "expires_at": "2099-01-01T00:00:00Z"},
    ],
)
def test_a_reply_missing_its_token_expiry_or_repository_is_refused(
    reply: Mapping[str, Any],
) -> None:
    broker, time = Broker(), Time()
    broker.reply = reply
    with pytest.raises(PublishError, match=r"not what was expected|different repository"):
        tokens(broker, time).current()


def test_an_invoke_error_passes_through_and_the_next_call_tries_again() -> None:
    time = Time()
    calls: list[str] = []

    def flaky(run_id: str) -> Mapping[str, Any]:
        calls.append(run_id)
        if len(calls) == 1:
            raise PublishError("the token function could not be invoked (ReadTimeoutError)")
        return {"token": "t", "expires_at": "2099-01-01T00:00:00Z", "repository": REPOSITORY}

    held = BrokeredTokens(RUN_ID, REPOSITORY, flaky, wall=time)
    with pytest.raises(PublishError, match="could not be invoked"):
        held.current()
    assert held.current() == "t"


def test_the_repr_shows_no_token() -> None:
    broker, time = Broker(), Time()
    held = tokens(broker, time)
    held.current()
    assert "token-1" not in repr(held)


def test_a_function_in_the_environment_is_the_whole_configuration() -> None:
    config = configuration({"RELAY_GITHUB_TOKEN_FUNCTION": " relay-github-token "})
    assert config == AppConfig("", NO_KEY, "https://api.github.com", "relay-github-token")


def test_a_function_makes_the_key_file_and_app_id_unnecessary_and_unread(tmp_path: Path) -> None:
    missing = tmp_path / "absent.pem"
    config = configuration(
        {
            "RELAY_GITHUB_TOKEN_FUNCTION": "f",
            "RELAY_GITHUB_APP_KEY_FILE": str(missing),
            "RELAY_GITHUB_APP_ID": "12",
            "RELAY_GITHUB_API": "http://127.0.0.1:1/",
        }
    )
    assert config.function == "f"
    assert config.key_file == NO_KEY
    assert config.app_id == ""
    assert config.api == "http://127.0.0.1:1"


def test_without_a_function_the_key_file_and_app_id_are_still_required() -> None:
    with pytest.raises(PublishError, match="RELAY_GITHUB_APP_ID and RELAY_GITHUB_APP_KEY_FILE"):
        configuration({"RELAY_GITHUB_TOKEN_FUNCTION": "  "})
    with pytest.raises(PublishError, match="is not an http or https URL"):
        configuration({"RELAY_GITHUB_TOKEN_FUNCTION": "f", "RELAY_GITHUB_API": "ftp://x"})


def test_a_session_without_a_run_cannot_use_the_function() -> None:
    config = AppConfig("", NO_KEY, "http://127.0.0.1:1", "f")
    with pytest.raises(PublishError, match="needs the run's id"):
        AppSession(REPOSITORY, config)


def broker_session(github: FakeGitHub, invoke: Callable[[str], Mapping[str, Any]]) -> AppSession:
    config = AppConfig("", NO_KEY, github.url, "f")
    clock = github.clock
    return AppSession(
        "sean-reid/relay", config, clock.sleep, wall=clock.wall, run_id=RUN_ID, invoke=invoke
    )


def test_a_session_reads_pull_requests_with_the_brokered_token_and_holds_no_key(
    github: FakeGitHub,
) -> None:
    calls: list[str] = []

    def invoke(run_id: str) -> Mapping[str, Any]:
        calls.append(run_id)
        return {
            "token": TOKEN,
            "expires_at": "2099-01-01T00:00:00Z",
            "repository": "sean-reid/relay",
        }

    session = broker_session(github, invoke)
    session.find("sean-reid/relay", "relay/run-abcd1234", "main")
    session.find("sean-reid/relay", "relay/run-abcd1234", "main")
    assert session.token() == TOKEN
    assert calls == [RUN_ID]
    assert set(github.authorizations) == {TOKEN}
    assert all(not seen.path.startswith("/app") for seen in github.requests)
    session.close()


def test_a_token_github_rejects_is_dropped_and_asked_for_again(github: FakeGitHub) -> None:
    answers = iter(["stale", TOKEN])
    calls: list[str] = []

    def invoke(run_id: str) -> Mapping[str, Any]:
        calls.append(run_id)
        return {
            "token": next(answers),
            "expires_at": "2099-01-01T00:00:00Z",
            "repository": "sean-reid/relay",
        }

    session = broker_session(github, invoke)
    session.find("sean-reid/relay", "relay/run-abcd1234", "main")
    assert calls == [RUN_ID, RUN_ID]
    assert github.authorizations == ["stale", TOKEN]
    session.close()


def test_the_words_hidden_from_a_recorded_problem_have_no_key_file_in_broker_mode(
    tmp_path: Path,
) -> None:
    backend = file_backend(tmp_path / "store")
    brokered = hidden_strings(backend, AppConfig("", NO_KEY, "http://x", "f"), None)
    keyed = hidden_strings(backend, AppConfig("1", tmp_path / "k.pem"), None)
    assert "the key file" not in [label for _, label in brokered]
    assert (str(tmp_path / "k.pem"), "the key file") in keyed


def lambda_client() -> Any:
    return boto3.session.Session().client(
        "lambda", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y"
    )


def stubbed_lambda(
    monkeypatch: pytest.MonkeyPatch, body: bytes, function_error: str | None = None
) -> Stubber:
    client = lambda_client()
    stubber = Stubber(client)
    reply: dict[str, Any] = {
        "StatusCode": 200,
        "Payload": StreamingBody(io.BytesIO(body), len(body)),
    }
    if function_error:
        reply["FunctionError"] = function_error
    stubber.add_response(
        "invoke",
        reply,
        {
            "FunctionName": "relay-github-token",
            "Qualifier": "live",
            "InvocationType": "RequestResponse",
            "Payload": json.dumps({"run_id": RUN_ID}).encode(),
        },
    )
    stubber.activate()
    monkeypatch.setattr("relay_publish.brokered._client", lambda: client)
    return stubber


def test_the_real_invoke_calls_the_live_alias_once_and_parses_the_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = json.dumps({"refused": "no_run"}).encode()
    stubber = stubbed_lambda(monkeypatch, body)
    assert lambda_invoker("relay-github-token")(RUN_ID) == {"refused": "no_run"}
    stubber.assert_no_pending_responses()


def test_a_function_error_repeats_nothing_of_the_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stubbed_lambda(monkeypatch, b'{"errorMessage": "ghs_leaked"}', "Unhandled")
    with pytest.raises(PublishError, match="the token function failed") as raised:
        lambda_invoker("relay-github-token")(RUN_ID)
    assert "ghs_leaked" not in str(raised.value)


@pytest.mark.parametrize("body", [b"not json", b"[1]", b'"text"'])
def test_a_reply_that_is_not_a_json_object_is_refused(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    stubbed_lambda(monkeypatch, body)
    with pytest.raises(PublishError, match="reply was not"):
        lambda_invoker("relay-github-token")(RUN_ID)


def test_an_error_from_the_call_names_its_type_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = lambda_client()
    stubber = Stubber(client)
    stubber.add_client_error("invoke", "TooManyRequestsException", "ghs_leaked in the message")
    stubber.activate()
    monkeypatch.setattr("relay_publish.brokered._client", lambda: client)
    with pytest.raises(
        PublishError, match=r"could not be invoked \(TooManyRequestsException\)"
    ) as raised:
        lambda_invoker("relay-github-token")(RUN_ID)
    assert "ghs_leaked" not in str(raised.value)


def test_a_nul_in_a_message_is_dropped_and_the_names_come_back_in_order() -> None:
    from relay_publish.scrub import sentence

    text = "bad \x000\x00 /relay/secrets/github-app-id then /relay/config/broker_repositories"
    assert sentence(PublishError(text)) == (
        "Bad 0 /relay/secrets/github-app-id then /relay/config/broker_repositories."
    )
