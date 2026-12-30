"""The function with ntfy beside Pushover: what goes to each, and when a record is retried.

SSM is moto's and both services are local HTTP servers."""

import contextlib
import itertools
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from pushover_server import Reply, Server, serving

from notify_support import LINK_PREFIX, TOKEN, TOKEN_PARAMETER, USER, USER_PARAMETER, record
from relay_domain import ntfy as ntfy_rules
from relay_domain.phone import UndeliveredError
from relay_notify.cap import ORDINARY_PER_HOUR, Cap
from relay_notify.service import Notifier, NtfyParameters

TOPIC = "octo-example-topic-0123"
NTFY_TOKEN = "tk_octoexampletoken0123"
NAMES = NtfyParameters(
    "/relay/secrets/ntfy-topic", "/relay/secrets/ntfy-url", "/relay/secrets/ntfy-token"
)
TITLE, TEXT = "A title of the run", "The text of the notice."
PUSHOVER_OK, NTFY_OK = Reply(), Reply(body='{"id":"abc123"}')
OUTCOMES = {"ok": None, "retry": 503, "refused": 403}


@dataclass
class World:
    ssm: Any
    pushover: Server
    ntfy: Server

    def store(self, name: str, value: str) -> None:
        self.ssm.put_parameter(Name=name, Value=value, Type="SecureString", Overwrite=True)

    def pushover_set_up(self) -> None:
        self.store(TOKEN_PARAMETER, TOKEN)
        self.store(USER_PARAMETER, USER)

    def ntfy_set_up(self) -> None:
        self.store(NAMES.topic, TOPIC)
        self.store(NAMES.url, self.ntfy.base_url)

    def notifier(self, **options: Any) -> Notifier:
        options = {"ntfy_parameters": NAMES, "link_prefix": LINK_PREFIX, **options}
        return Notifier(
            self.ssm,
            TOKEN_PARAMETER,
            USER_PARAMETER,
            base_url=self.pushover.base_url,
            **options,
        )

    def answer(self, pushover: str, ntfy: str) -> None:
        for server, outcome, fine in (
            (self.pushover, pushover, PUSHOVER_OK),
            (self.ntfy, ntfy, NTFY_OK),
        ):
            status = OUTCOMES[outcome]
            server.reply = fine if status is None else Reply(status=status, body=TOPIC)

    def published(self) -> list[dict[str, Any]]:
        return [json.loads(seen.raw) for seen in self.ntfy.seen]


@pytest.fixture
def world() -> Iterator[World]:
    with mock_aws(), serving() as pushover, serving() as ntfy:
        ntfy.reply = NTFY_OK
        yield World(boto3.client("ssm", region_name="eu-west-2"), pushover, ntfy)


def event(**attributes: str) -> dict[str, Any]:
    return {"Records": [record(TITLE, TEXT, relay_kind="notice", **attributes)]}


def quiet(caplog: pytest.LogCaptureFixture, *more: object) -> None:
    text = " ".join(
        [r.getMessage() + repr(r.__dict__) for r in caplog.records] + [str(m) for m in more]
    )
    for secret in (TOPIC, NTFY_TOKEN, TOKEN, USER, TITLE, TEXT):
        assert secret not in text


@pytest.mark.parametrize(("pushover", "ntfy"), list(itertools.product(OUTCOMES, OUTCOMES)))
def test_a_record_is_retried_only_when_neither_took_it_and_one_may_yet(
    world: World, caplog: pytest.LogCaptureFixture, pushover: str, ntfy: str
) -> None:
    caplog.set_level(logging.INFO, "relay_notify")
    world.pushover_set_up()
    world.ntfy_set_up()
    world.answer(pushover, ntfy)
    taken = "ok" in (pushover, ntfy)
    retried = not taken and "retry" in (pushover, ntfy)
    if retried:
        with pytest.raises(UndeliveredError) as raised:
            world.notifier().process(event())
        assert not raised.value.permanent
        quiet(caplog, raised.value)
    else:
        world.notifier().process(event())
        quiet(caplog)
    assert (len(world.pushover.seen), len(world.ntfy.seen)) == (1, 1)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    dropped = [m for m in errors if m.startswith("a notice was dropped")]
    assert bool(dropped) == (pushover == ntfy == "refused")
    if taken and "refused" in (pushover, ntfy):
        (said,) = errors
        assert "another took" in said
    if taken and "retry" in (pushover, ntfy):
        assert [r for r in caplog.records if r.levelno == logging.WARNING]


def test_ntfy_alone_gets_the_title_text_priority_token_and_link(world: World) -> None:
    world.ntfy_set_up()
    world.store(NAMES.token, NTFY_TOKEN)
    link = f"{LINK_PREFIX}runs/r"
    world.notifier().process(event(relay_urgent="true", relay_link=link))
    assert world.published() == [
        {"topic": TOPIC, "title": TITLE, "message": TEXT, "priority": 4, "click": link}
    ]
    assert world.ntfy.seen[0].headers["authorization"] == f"Bearer {NTFY_TOKEN}"
    assert world.pushover.seen == []


ACCOUNT = "123456789012"
ALARM_ARN = f"arn:aws:cloudwatch:eu-west-2:{ACCOUNT}:alarm:relay-worker-status"
# The message a metric alarm sends to a topic, as CloudWatch documents it.
ALARM = json.dumps(
    {
        "AlarmName": "relay-worker-status",
        "AlarmDescription": "The worker failed its status check",
        "AWSAccountId": ACCOUNT,
        "AlarmConfigurationUpdatedTimestamp": "2026-12-01T09:00:00.000+0000",
        "NewStateValue": "ALARM",
        "NewStateReason": "Threshold Crossed: 1 datapoint [1.0] was greater than the threshold (0.0).",
        "StateChangeTime": "2026-12-30T09:00:00.000+0000",
        "Region": "EU (London)",
        "AlarmArn": ALARM_ARN,
        "OldStateValue": "OK",
        "OKActions": [],
        "AlarmActions": [f"arn:aws:sns:eu-west-2:{ACCOUNT}:relay-owner"],
        "InsufficientDataActions": [],
        "Trigger": {
            "MetricName": "StatusCheckFailed",
            "Namespace": "AWS/EC2",
            "StatisticType": "Statistic",
            "Statistic": "MAXIMUM",
            "Unit": None,
            "Dimensions": [{"value": "i-0abcdef1234567890", "name": "InstanceId"}],
            "Period": 60,
            "EvaluationPeriods": 1,
            "ComparisonOperator": "GreaterThanThreshold",
            "Threshold": 0.0,
            "TreatMissingData": "missing",
            "EvaluateLowSampleCountPercentile": "",
        },
    }
)
BUDGET = f"""AWS Budget Notification December 30, 2026
AWS Account {ACCOUNT}

Dear AWS Customer,

You requested that we alert you when the ACTUAL Cost associated with your relay-monthly budget is
greater than $40.00 for the current month. The ACTUAL Cost associated with this budget is $41.73.

Budget Name: relay-monthly
Budget Type: Cost
Budgeted Amount: $50.00
Alert Type: ACTUAL
Alert Threshold: > $40.00
ACTUAL Amount: $41.73

arn:aws:budgets::{ACCOUNT}:budget/relay-monthly
"""
PRIVATE = (ACCOUNT, "arn:aws", "relay-worker", "relay-monthly", "$", "41.73", "i-0abc", "London")


@pytest.mark.parametrize(
    ("subject", "message"),
    [
        ('ALARM: "relay-worker-status" in EU (London)', ALARM),
        ("AWS Budgets: relay-monthly has exceeded your alert threshold", BUDGET),
        (None, f"anything at all about {ALARM_ARN} and $41.73"),
    ],
)
@pytest.mark.parametrize("kind", [{}, {"relay_kind": "something-else"}])
def test_a_message_relay_did_not_write_reaches_ntfy_as_a_fixed_sentence(
    world: World, subject: str | None, message: str, kind: dict[str, str]
) -> None:
    world.pushover_set_up()
    world.ntfy_set_up()
    event = {"Records": [record(subject, message, **kind, relay_link=f"{LINK_PREFIX}runs/r")]}
    world.notifier().process(event)
    assert world.published() == [
        {
            "topic": TOPIC,
            "title": "relay: AWS alert",
            "message": "An AWS alarm or budget alert fired for your relay install. "
            "The details are in your email.",
            "priority": 3,
        }
    ]
    raw = world.ntfy.seen[0].raw + str(world.ntfy.seen[0].headers)
    for private in PRIVATE:
        assert private not in raw
    # Pushover is given the message as it came.
    (pushed,) = world.pushover.seen
    assert pushed.form["title"] == (subject or "relay")


def test_with_neither_service_set_up_nothing_is_sent_or_raised(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.notifier().process(event())
    assert world.pushover.seen == []
    assert world.ntfy.seen == []
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_a_removed_topic_stops_at_the_next_record(world: World) -> None:
    world.ntfy_set_up()
    sender = world.notifier()
    sender.process(event())
    world.ssm.delete_parameter(Name=NAMES.topic)
    sender.process(event())
    assert len(world.ntfy.seen) == 1


SIGNED = f"{LINK_PREFIX}a/signed-token"
PAGE = f"{LINK_PREFIX}questions#question-r-q"
OPTIONS = json.dumps([{"label": "LEAK-choice", "url": f"{SIGNED}-1"}])


@pytest.mark.parametrize(
    ("attributes", "click"),
    [
        ({"relay_link": SIGNED, "relay_page": PAGE, "relay_options": OPTIONS}, PAGE),
        ({"relay_link": SIGNED, "relay_options": OPTIONS}, None),
        ({"relay_link": SIGNED, "relay_page": SIGNED}, None),
        ({"relay_link": PAGE, "relay_page": "https://evil.example/runs/r"}, None),
    ],
)
def test_ntfy_never_gets_a_choice_or_a_signed_link(
    world: World, attributes: dict[str, str], click: str | None
) -> None:
    world.ntfy_set_up()
    world.notifier().process(event(**attributes))
    (seen,) = world.ntfy.seen
    assert "LEAK" not in seen.raw
    assert "signed-token" not in seen.raw
    assert json.loads(seen.raw).get("click") == click


@pytest.mark.parametrize(
    ("name", "value"),
    [(NAMES.topic, "short"), (NAMES.url, "http://ntfy.example.com"), (NAMES.token, "a b")],
)
def test_settings_that_are_not_valid_are_logged_without_their_values_and_dropped(
    world: World, caplog: pytest.LogCaptureFixture, name: str, value: str
) -> None:
    world.ntfy_set_up()
    world.store(name, value)
    world.notifier().process(event())
    assert world.ntfy.seen == []
    assert [r for r in caplog.records if r.levelno == logging.ERROR]
    text = " ".join(r.getMessage() for r in caplog.records)
    assert value not in text


def test_one_pushover_parameter_alone_does_not_hold_back_a_notice_ntfy_took(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.store(TOKEN_PARAMETER, TOKEN)
    world.ntfy_set_up()
    world.notifier().process(event())
    assert len(world.ntfy.seen) == 1
    assert "could not be read" in " ".join(r.getMessage() for r in caplog.records)


def test_one_pushover_parameter_alone_with_ntfy_down_is_retried(world: World) -> None:
    world.store(TOKEN_PARAMETER, TOKEN)
    world.ntfy_set_up()
    world.answer("ok", "retry")
    with pytest.raises(ClientError):
        world.notifier().process(event())


def denied_ntfy(world: World) -> None:
    read = world.ssm.get_parameter

    def get_parameter(**options: Any) -> Any:
        if options["Name"] == NAMES.topic:
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetParameter")
        return read(**options)

    world.ssm.get_parameter = get_parameter


def test_an_unreadable_ntfy_topic_does_not_send_pushover_twice(world: World) -> None:
    world.pushover_set_up()
    denied_ntfy(world)
    world.notifier().process(event())
    assert len(world.pushover.seen) == 1


def test_an_unreadable_ntfy_topic_and_no_pushover_is_retried(world: World) -> None:
    denied_ntfy(world)
    with pytest.raises(ClientError):
        world.notifier().process(event())


def test_a_server_that_drips_its_reply_is_given_up_on_and_pushover_is_not_sent_again(
    world: World,
) -> None:
    world.pushover_set_up()
    world.ntfy_set_up()
    world.ntfy.reply = Reply(drip=0.05)
    world.notifier(timeout=0.3).process(event())
    assert len(world.pushover.seen) == 1


@pytest.mark.parametrize(("ntfy", "kept"), [("ok", 1), ("retry", 0)])
def test_a_place_in_the_cap_is_kept_when_either_service_takes_the_notice(
    world: World, ntfy: str, kept: int
) -> None:
    world.pushover_set_up()
    world.ntfy_set_up()
    world.answer("retry", ntfy)
    dynamodb = boto3.client("dynamodb", region_name="eu-west-2")
    dynamodb.create_table(
        TableName="relay",
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    cap = Cap(dynamodb, "relay")
    released: list[bool] = []
    give_back = cap.release
    cap.release = lambda urgent, at: released.append(urgent) or give_back(urgent, at)  # type: ignore[method-assign,func-returns-value]
    if kept:
        world.notifier(cap=cap).process(event())
    else:
        with pytest.raises(UndeliveredError):
            world.notifier(cap=cap).process(event())
    assert len(released) == 1 - kept


@pytest.mark.parametrize(("status", "said"), [("retry", "not delivered"), ("refused", "dropped")])
def test_pushovers_failure_is_logged_when_the_ntfy_topic_cannot_be_read(
    world: World, caplog: pytest.LogCaptureFixture, status: str, said: str
) -> None:
    world.pushover_set_up()
    world.answer(status, "ok")
    denied_ntfy(world)
    with pytest.raises(ClientError):
        world.notifier().process(event())
    assert any(
        said in r.getMessage() and str(OUTCOMES[status]) in r.getMessage() for r in caplog.records
    )


def cap_in(region: str) -> Cap:
    dynamodb = boto3.client("dynamodb", region_name=region)
    dynamodb.create_table(
        TableName="relay",
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return Cap(dynamodb, "relay")


def test_the_notice_that_notices_are_being_dropped_reaches_ntfy_whole(world: World) -> None:
    world.ntfy_set_up()
    sender = world.notifier(cap=cap_in("eu-west-2"), clock=lambda: 1_800_000_000.0)
    for _ in range(ORDINARY_PER_HOUR + 1):
        sender.process(event())
    assert len(world.ntfy.seen) == ORDINARY_PER_HOUR + 1
    announced = world.published()[-1]
    assert (announced["title"], announced["message"]) == (
        "relay",
        "ordinary notices are being dropped until 09:00 UTC",
    )


@pytest.mark.parametrize("stored_url", [True, False])
@pytest.mark.parametrize("moment", [1, 2, 3, 4])
def test_a_move_made_while_the_settings_are_read_never_sends_the_new_token_to_the_old_server(
    world: World, monkeypatch: pytest.MonkeyPatch, stored_url: bool, moment: int
) -> None:
    world.ntfy_set_up()
    world.store(NAMES.token, NTFY_TOKEN)
    if not stored_url:
        # No stored server means the public one, stood in for by the old server.
        monkeypatch.setattr(ntfy_rules, "NTFY", world.ntfy.base_url)
        world.ssm.delete_parameter(Name=NAMES.url)
    with serving() as other:
        other.reply = NTFY_OK
        read = world.ssm.get_parameter
        # The two Pushover parameters are read first, so ntfy's topic is read number 1.
        reads = itertools.count(-1)

        def move() -> None:
            """As `notify ntfy --url --token-env` does it."""
            world.ssm.delete_parameters(Names=[NAMES.topic, NAMES.token])
            world.store(NAMES.url, other.base_url)
            world.store(NAMES.token, "tk_of_the_new_server")
            world.store(NAMES.topic, TOPIC)

        def get_parameter(**options: Any) -> Any:
            if next(reads) == moment:
                move()
            return read(**options)

        world.ssm.get_parameter = get_parameter
        sender = world.notifier()
        with contextlib.suppress(UndeliveredError):
            sender.process(event())
        for seen in world.ntfy.seen:
            assert "tk_of_the_new_server" not in str(seen.headers)
        world.ssm.get_parameter = read
        sender.process(event())
        assert other.seen[-1].headers["authorization"] == "Bearer tk_of_the_new_server"
