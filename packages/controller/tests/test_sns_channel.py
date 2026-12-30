import json
import threading
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from botocore.validate import validate_parameters

from relay_controller.channel_factory import channel_from_settings
from relay_controller.channels import ChannelError, PushoverChannel, error_word, notice_of
from relay_controller.messages import Ident, Kind, Message, compose, question_key, run_key
from relay_controller.sns_channel import SnsChannel, sns_from_environment
from relay_domain import notice as contract
from relay_domain.states import RunState

TOPIC = "arn:aws:sns:eu-west-2:123456789012:relay-owner"
RUN = Ident("0194f5a0-0000-7000-8000-000000000001")
WHEN = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
DASHBOARD = "https://relay.example.com"


@pytest.fixture(autouse=True)
def aws(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    for name in ("RELAY_NOTICE_TOPIC_ARN", "PUSHOVER_API_TOKEN", "PUSHOVER_USER_KEY"):
        monkeypatch.delenv(name, raising=False)


def failed_run(urgent: bool | None = None) -> Message:
    return compose(
        Kind.RUN_FAILED,
        run_key(RUN, RunState.FAILED),
        project=Ident("finite-model"),
        run_id=RUN,
        state=RunState.FAILED,
        at=WHEN,
        urgent=urgent,
    )


def topic(dashboard: str | None = DASHBOARD) -> tuple[SnsChannel, Stubber]:
    client = boto3.client("sns", region_name="eu-west-2")
    stubber = Stubber(client)
    return SnsChannel(TOPIC, dashboard=dashboard, client=client), stubber


def test_a_message_is_one_publish_with_the_subject_the_text_and_the_three_attributes() -> None:
    channel, stubber = topic()
    message = failed_run()
    stubber.add_response(
        "publish",
        {"MessageId": "m-1"},
        {
            "TopicArn": TOPIC,
            "Subject": message.title,
            "Message": json.dumps(
                {"default": message.body, "email": f"{message.body}\n\n{DASHBOARD}/runs/{RUN}"}
            ),
            "MessageStructure": "json",
            "MessageAttributes": {
                "relay.kind": {"DataType": "String", "StringValue": "notice"},
                "relay.urgent": {"DataType": "String", "StringValue": "true"},
                "relay.link": {"DataType": "String", "StringValue": f"{DASHBOARD}/runs/{RUN}"},
            },
        },
    )
    with stubber:
        channel.send(message)
    stubber.assert_no_pending_responses()


def test_a_message_with_no_link_or_no_dashboard_goes_without_the_link_attribute() -> None:
    channel, stubber = topic(dashboard=None)
    stubber.add_response(
        "publish",
        {"MessageId": "m-1"},
        {
            "TopicArn": TOPIC,
            "Subject": failed_run().title,
            "Message": json.dumps({"default": failed_run().body, "email": failed_run().body}),
            "MessageStructure": "json",
            "MessageAttributes": {
                "relay.kind": {"DataType": "String", "StringValue": "notice"},
                "relay.urgent": {"DataType": "String", "StringValue": "false"},
            },
        },
    )
    with stubber:
        channel.send(failed_run(urgent=False))
    stubber.assert_no_pending_responses()


def test_a_message_outside_the_limits_is_refused_for_good_before_any_publish() -> None:
    channel, stubber = topic()
    message = failed_run()
    long = Message(**{**message.__dict__, "body": "x" * 1025})
    with stubber, pytest.raises(ChannelError) as raised:
        channel.send(long)
    assert raised.value.permanent
    assert error_word(raised.value) == "ChannelRefused"
    assert raised.value.__context__ is None


@pytest.mark.parametrize(
    "code",
    [
        "NotFound",
        "InvalidParameter",
        "InvalidParameterValue",
        "NotFoundException",
        "ValidationError",
        "ValidationException",
    ],
)
def test_a_refusal_the_topic_will_always_give_will_not_pass(code: str) -> None:
    channel, stubber = topic()
    stubber.add_client_error("publish", code, "no", 400)
    with stubber, pytest.raises(ChannelError) as raised:
        channel.send(failed_run())
    assert raised.value.permanent
    assert raised.value.code == code
    assert code in str(raised.value)


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("AuthorizationError", 403),
        ("AccessDenied", 403),
        ("AccessDeniedException", 400),
        ("SomethingNew", 403),
        ("Throttling", 403),
        ("ExpiredToken", 400),
        ("RequestExpired", 400),
        ("InvalidClientTokenId", 403),
        ("SignatureDoesNotMatch", 403),
        ("KMSAccessDenied", 400),
        ("KMSDisabled", 400),
        ("EndpointDisabled", 400),
    ],
)
def test_a_denial_or_a_credential_or_key_state_may_pass_and_keeps_its_code(
    code: str, status: int
) -> None:
    channel, stubber = topic()
    stubber.add_client_error("publish", code, "no", status)
    with stubber, pytest.raises(ChannelError) as raised:
        channel.send(failed_run())
    assert not raised.value.permanent
    assert raised.value.code == code
    assert error_word(raised.value) == "ChannelError"


def test_what_the_service_says_in_its_code_is_not_carried_unless_it_is_a_name() -> None:
    channel, stubber = topic()
    stubber.add_client_error("publish", "AccessDenied: arn:aws:iam::1:role/x", "no", 403)
    with stubber, pytest.raises(ChannelError) as raised:
        channel.send(failed_run())
    assert raised.value.code is None
    assert "arn" not in str(raised.value)


@pytest.mark.parametrize(
    "code",
    [
        "Throttled",
        "InternalError",
        "ServiceUnavailable",
        "KMSThrottling",
        "ThrottledException",
        "RequestTimeout",
    ],
)
def test_any_other_service_error_may_pass(code: str) -> None:
    channel, stubber = topic()
    stubber.add_client_error("publish", code, "slow", 500)
    with stubber, pytest.raises(ChannelError) as raised:
        channel.send(failed_run())
    assert not raised.value.permanent
    assert error_word(raised.value) == "ChannelError"


def test_a_throttle_carries_the_wait_the_service_asked_for() -> None:
    channel, stubber = topic()
    stubber.add_client_error(
        "publish", "Throttled", "slow", 429, response_meta={"HTTPHeaders": {"retry-after": "7"}}
    )
    with stubber, pytest.raises(ChannelError) as raised:
        channel.send(failed_run())
    assert raised.value.retry_after == 7.0


def test_a_topic_that_cannot_be_reached_may_pass() -> None:
    client = boto3.client("sns", region_name="eu-west-2", endpoint_url="http://127.0.0.1:1")
    channel = SnsChannel(TOPIC, client=client, timeout=1)
    with pytest.raises(ChannelError) as raised:
        channel.send(failed_run())
    assert not raised.value.permanent


def test_a_topic_that_does_not_answer_in_time_may_pass() -> None:
    release = threading.Event()

    class Slow:
        def publish(self, **_: Any) -> None:
            release.wait(5)

    channel = SnsChannel(TOPIC, client=Slow(), timeout=0.05)
    with pytest.raises(ChannelError, match="in time") as raised:
        channel.send(failed_run())
    release.set()
    assert not raised.value.permanent


@pytest.mark.parametrize("arn", ["", "relay-owner", "arn:aws:sqs:eu-west-2:123456789012:q"])
def test_only_a_topic_arn_is_taken(arn: str) -> None:
    with pytest.raises(ValueError, match="topic ARN"):
        SnsChannel(arn)


def test_a_bad_dashboard_address_is_refused() -> None:
    with pytest.raises(ValueError, match="https"):
        SnsChannel(TOPIC, dashboard="ftp://x.example")


def test_the_environment_builds_a_topic_channel_only_when_the_arn_is_set() -> None:
    assert sns_from_environment({}) is None
    assert sns_from_environment({"RELAY_NOTICE_TOPIC_ARN": " "}) is None
    assert isinstance(sns_from_environment({"RELAY_NOTICE_TOPIC_ARN": TOPIC}), SnsChannel)


def test_the_loops_take_the_topic_when_it_is_set_else_pushover_else_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert channel_from_settings() is None
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "t")
    monkeypatch.setenv("PUSHOVER_USER_KEY", "u")
    assert isinstance(channel_from_settings(), PushoverChannel)
    monkeypatch.setenv("RELAY_NOTICE_TOPIC_ARN", TOPIC)
    assert isinstance(channel_from_settings(), SnsChannel)


def test_a_bad_dashboard_address_stops_the_loop_before_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAY_NOTICE_TOPIC_ARN", TOPIC)
    monkeypatch.setenv("RELAY_DASHBOARD_URL", "ftp://x.example")
    with pytest.raises(ValueError, match="https"):
        channel_from_settings()


def titled(title: str) -> Message:
    return Message(**{**failed_run().__dict__, "title": title})


def publish_parameters(message: Message) -> dict[str, Any]:
    notice = notice_of(message, DASHBOARD)
    return {
        "TopicArn": TOPIC,
        "Subject": notice.title,
        "Message": json.dumps({"default": notice.body, "email": f"{notice.body}\n\n{notice.link}"}),
        "MessageStructure": "json",
        "MessageAttributes": contract.attributes(notice),
    }


def publish_shape() -> Any:
    client = boto3.client("sns", region_name="eu-west-2")
    return client.meta.service_model.operation_model("Publish").input_shape


def test_a_subject_at_the_limit_passes_the_publish_models_own_validation_and_the_stubber() -> None:
    at_limit = titled("r" * contract.MAX_SUBJECT)
    params = publish_parameters(at_limit)
    validate_parameters(params, publish_shape())
    channel, stubber = topic()
    stubber.add_response("publish", {"MessageId": "m-1"}, params)
    with stubber:
        channel.send(at_limit)
    stubber.assert_no_pending_responses()


def test_a_subject_over_the_limit_is_refused_here_because_the_model_has_no_length_bound() -> None:
    over = titled("r" * (contract.MAX_SUBJECT + 1))
    subject = publish_shape().members["Subject"]
    validate_parameters(publish_parameters(over), publish_shape())
    assert "max" not in subject.metadata
    assert "100 characters" in subject.documentation
    channel, stubber = topic()
    with stubber, pytest.raises(ChannelError) as raised:
        channel.send(over)
    assert raised.value.permanent
    stubber.assert_no_pending_responses()


def test_a_signed_question_carries_its_plain_page_and_the_email_never_the_signed_link() -> None:
    message = compose(
        Kind.QUESTION,
        question_key(RUN, Ident("api-1")),
        project=Ident("finite-model"),
        run_id=RUN,
        question_id=Ident("api-1-1"),
        count=1,
        at=WHEN,
        answer_version=0,
    )
    client = boto3.client("sns", region_name="eu-west-2")
    seen: list[dict[str, Any]] = []
    client.meta.events.register(
        "before-parameter-build.sns.Publish", lambda params, **_: seen.append(dict(params))
    )
    stubber = Stubber(client)
    stubber.add_response("publish", {"MessageId": "m-1"})
    with stubber:
        SnsChannel(TOPIC, dashboard=DASHBOARD, answer_key="k" * 32, client=client).send(message)
    (request,) = seen
    attributes = request["MessageAttributes"]
    page = f"{DASHBOARD}{message.link}"
    assert attributes["relay.link"]["StringValue"].startswith(f"{DASHBOARD}/a/")
    assert attributes["relay.page"]["StringValue"] == page
    assert json.loads(request["Message"]) == {
        "default": message.body,
        "email": f"{message.body}\n\n{page}",
    }
