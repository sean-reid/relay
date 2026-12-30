import json
import logging
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from pushover_server import Reply, Server
from pushover_server import pushover as pushover

from notify_support import (
    TOKEN,
    TOKEN_PARAMETER,
    USER,
    USER_PARAMETER,
    notifier,
    read_secrets,
    record,
)
from relay_domain.phone import UndeliveredError
from relay_notify import handler

SSM = tuple[Any, Stubber]


def hidden(caplog: pytest.LogCaptureFixture, *more: object) -> None:
    text = " ".join(
        [r.getMessage() + repr(r.__dict__) for r in caplog.records] + [str(m) for m in more]
    )
    assert TOKEN not in text
    assert USER not in text


def test_a_plain_message_goes_with_its_subject_as_the_title_at_normal_priority(
    pushover: Server, ssm: SSM
) -> None:
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(
            {"Records": [record("Disk is filling", "90 percent")]}
        )
    (seen,) = pushover.seen
    assert (seen.method, seen.path) == ("POST", "/1/messages.json")
    assert seen.form == {
        "token": TOKEN,
        "user": USER,
        "title": "Disk is filling",
        "message": "90 percent",
        "priority": "0",
    }


def test_a_cloudwatch_alarm_arrives_as_its_name_and_reason(pushover: Server, ssm: SSM) -> None:
    alarm = json.dumps(
        {"AlarmName": "relay-notify-errors", "NewStateReason": "1 error", "Region": "x"}
    )
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(
            {"Records": [record('ALARM: "relay-notify-errors"', alarm)]}
        )
    (seen,) = pushover.seen
    assert seen.form["title"] == 'ALARM: "relay-notify-errors"'
    assert seen.form["message"] == "relay-notify-errors: 1 error"
    assert seen.form["priority"] == "0"


def test_a_notice_keeps_its_priority_and_link(pushover: Server, ssm: SSM) -> None:
    read_secrets(ssm[1])
    event = {
        "Records": [
            record(
                "Run failed",
                "It failed.",
                relay_kind="notice",
                relay_urgent="true",
                relay_link="https://relay.example.com/runs/r",
            )
        ]
    }
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(event)
    (seen,) = pushover.seen
    assert (seen.form["priority"], seen.form["url"]) == ("1", "https://relay.example.com/runs/r")


def test_a_gzip_compressed_acceptance_is_an_acceptance(pushover: Server, ssm: SSM) -> None:
    pushover.reply = Reply(gzip=True)
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process({"Records": [record("t", "b")]})
    assert len(pushover.seen) == 1


def test_a_compressed_refusal_is_read_and_dropped(
    pushover: Server, ssm: SSM, caplog: pytest.LogCaptureFixture
) -> None:
    pushover.reply = Reply(status=400, body='{"status":0}', gzip=True)
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process({"Records": [record("t", "b")]})
    assert len(pushover.seen) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_a_refusal_that_will_not_pass_is_logged_and_dropped_without_a_secret(
    pushover: Server, ssm: SSM, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    caplog.set_level(logging.DEBUG)
    pushover.reply = Reply(status=status, body=f'{{"token":"{TOKEN}","user":"{USER}"}}')
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process({"Records": [record("t", "b")]})
    assert len(pushover.seen) == 1
    (dropped,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert str(status) in dropped.getMessage()
    assert dropped.getMessage().startswith("a notice was dropped")
    hidden(caplog)


def test_a_redirect_is_not_followed_and_is_dropped(pushover: Server, ssm: SSM) -> None:
    pushover.reply = Reply(status=302, headers={"Location": f"{pushover.base_url}/elsewhere"})
    read_secrets(ssm[1])
    with ssm[1]:
        notifier(ssm, pushover.base_url).process({"Records": [record("t", "b")]})
    assert [seen.path for seen in pushover.seen] == ["/1/messages.json"]


@pytest.mark.parametrize("status", [429, 500, 503])
def test_a_failure_that_may_pass_raises_so_the_topic_retries(
    pushover: Server, ssm: SSM, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    caplog.set_level(logging.DEBUG)
    pushover.reply = Reply(status=status, body=TOKEN + USER)
    read_secrets(ssm[1])
    with ssm[1], pytest.raises(UndeliveredError) as raised:
        notifier(ssm, pushover.base_url).process({"Records": [record("t", "b")]})
    assert not raised.value.permanent
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    hidden(caplog, raised.value, repr(raised.value))


def test_a_reply_that_is_not_an_acceptance_raises(pushover: Server, ssm: SSM) -> None:
    pushover.reply = Reply(body="<html>maintenance</html>")
    read_secrets(ssm[1])
    with ssm[1], pytest.raises(UndeliveredError):
        notifier(ssm, pushover.base_url).process({"Records": [record("t", "b")]})


def test_pushover_unreachable_raises(ssm: SSM) -> None:
    read_secrets(ssm[1])
    with ssm[1], pytest.raises(UndeliveredError, match="reached") as raised:
        notifier(ssm, "http://127.0.0.1:1").process({"Records": [record("t", "b")]})
    assert not raised.value.permanent


def test_every_record_is_tried_before_a_failure_raises(pushover: Server, ssm: SSM) -> None:
    pushover.reply = Reply(status=503)
    read_secrets(ssm[1])
    event = {"Records": [record("one", "1"), record("two", "2")]}
    with ssm[1], pytest.raises(UndeliveredError):
        notifier(ssm, pushover.base_url).process(event)
    assert [seen.form["title"] for seen in pushover.seen] == ["one", "two"]


def test_the_parameters_are_read_once_for_every_record_this_environment_handles(
    pushover: Server, ssm: SSM
) -> None:
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url)
    with ssm[1]:
        sender.process({"Records": [record("one", "1")]})
        sender.process({"Records": [record("two", "2"), record("three", "3")]})
    ssm[1].assert_no_pending_responses()
    assert len(pushover.seen) == 3


def test_a_refusal_makes_the_next_record_read_the_parameters_again(
    pushover: Server, ssm: SSM
) -> None:
    read_secrets(ssm[1], times=2)
    sender = notifier(ssm, pushover.base_url)
    pushover.reply = Reply(status=400)
    with ssm[1]:
        sender.process({"Records": [record("one", "1")]})
        pushover.reply = Reply()
        sender.process({"Records": [record("two", "2")]})
    ssm[1].assert_no_pending_responses()
    assert len(pushover.seen) == 2


def test_parameters_that_cannot_be_read_raise_and_nothing_is_posted(
    pushover: Server, ssm: SSM, caplog: pytest.LogCaptureFixture
) -> None:
    ssm[1].add_client_error("get_parameter", "AccessDeniedException", f"no {TOKEN_PARAMETER}", 400)
    with ssm[1], pytest.raises(ClientError):
        notifier(ssm, pushover.base_url).process({"Records": [record("t", "b")]})
    assert pushover.seen == []
    assert [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_a_missing_second_parameter_raises_and_the_first_is_not_kept(
    pushover: Server, ssm: SSM
) -> None:
    ssm[1].add_response(
        "get_parameter",
        {
            "Parameter": {
                "Name": TOKEN_PARAMETER,
                "Type": "SecureString",
                "Value": TOKEN,
                "Version": 1,
            }
        },
    )
    ssm[1].add_client_error("get_parameter", "ParameterNotFound", USER_PARAMETER, 400)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url)
    with ssm[1]:
        with pytest.raises(ClientError):
            sender.process({"Records": [record("t", "b")]})
        sender.process({"Records": [record("t", "b")]})
    assert len(pushover.seen) == 1


@pytest.mark.parametrize("bad", [{}, {"Sns": None}, {"Sns": {"Subject": "s"}}, "text", None])
def test_a_record_that_is_not_a_topic_message_is_dropped(
    pushover: Server, ssm: SSM, caplog: pytest.LogCaptureFixture, bad: object
) -> None:
    with ssm[1]:
        notifier(ssm, pushover.base_url).process({"Records": [bad]})
    assert pushover.seen == []
    assert [r for r in caplog.records if r.levelno == logging.ERROR]


def test_an_event_with_no_records_does_nothing(pushover: Server, ssm: SSM) -> None:
    with ssm[1]:
        notifier(ssm, pushover.base_url).process({})
    assert pushover.seen == []


def test_a_notice_over_pushovers_limits_is_dropped_not_retried(pushover: Server, ssm: SSM) -> None:
    read_secrets(ssm[1])
    event = {"Records": [record("t", "b" * 2000, relay_kind="notice")]}
    with ssm[1]:
        notifier(ssm, pushover.base_url).process(event)
    assert pushover.seen == []


def test_the_entry_point_reads_its_parameter_names_and_address_from_the_environment(
    pushover: Server, ssm: SSM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(handler.TOKEN_PARAMETER, TOKEN_PARAMETER)
    monkeypatch.setenv(handler.USER_PARAMETER, USER_PARAMETER)
    monkeypatch.setenv(handler.BASE_URL, pushover.base_url)
    monkeypatch.setenv(handler.LINK_PREFIX, "https://relay.example.com/")
    monkeypatch.setattr(boto3, "client", lambda *_, **__: ssm[0])
    handler.notifier.cache_clear()
    read_secrets(ssm[1])
    try:
        with ssm[1]:
            handler.handle(
                {
                    "Records": [
                        record(
                            "From the entry point",
                            "ok",
                            relay_kind="notice",
                            relay_link="https://relay.example.com/runs/r",
                        )
                    ]
                },
                None,
            )
    finally:
        handler.notifier.cache_clear()
    (seen,) = pushover.seen
    assert seen.form["title"] == "From the entry point"
    assert seen.form["url"] == "https://relay.example.com/runs/r"


def test_the_address_is_pushovers_unless_it_is_a_loopback_one(
    ssm: SSM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(handler.TOKEN_PARAMETER, TOKEN_PARAMETER)
    monkeypatch.setenv(handler.USER_PARAMETER, USER_PARAMETER)
    monkeypatch.setenv(handler.BASE_URL, "https://evil.example.com")
    monkeypatch.setattr(boto3, "client", lambda *_, **__: ssm[0])
    handler.notifier.cache_clear()
    with pytest.raises(ValueError, match="fixed"):
        handler.handle({"Records": []})
    handler.notifier.cache_clear()


def sent_with_link(pushover: Server, ssm: SSM, link: str, prefix: str) -> dict[str, str]:
    read_secrets(ssm[1])
    event = {
        "Records": [record("t", "b", relay_kind="notice", relay_urgent="true", relay_link=link)]
    }
    with ssm[1]:
        notifier(ssm, pushover.base_url, link_prefix=prefix).process(event)
    (seen,) = pushover.seen
    return seen.form


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example/runs/r",
        "https://relay.example.com.evil.example/runs/r",
        "https://relay.example.com@evil.example/runs/r",
        "http://relay.example.com/runs/r",
    ],
)
def test_a_link_off_the_dashboard_is_dropped_and_the_notice_is_still_sent(
    pushover: Server, ssm: SSM, link: str
) -> None:
    form = sent_with_link(pushover, ssm, link, "https://relay.example.com/")
    assert "url" not in form
    assert "url_title" not in form
    assert (form["title"], form["priority"]) == ("t", "1")


def test_a_link_on_the_dashboard_is_kept(pushover: Server, ssm: SSM) -> None:
    form = sent_with_link(
        pushover, ssm, "https://relay.example.com/runs/r", "https://relay.example.com/"
    )
    assert (form["url"], form["url_title"]) == ("https://relay.example.com/runs/r", "Open in relay")


def test_with_no_prefix_every_link_is_dropped(pushover: Server, ssm: SSM) -> None:
    form = sent_with_link(pushover, ssm, "https://relay.example.com/runs/r", "")
    assert "url" not in form


def test_the_parameter_client_gives_up_inside_the_functions_time() -> None:
    retries = handler.CONFIG.__dict__["_user_provided_options"]["retries"]
    assert retries["total_max_attempts"] == handler.ATTEMPTS
    assert handler.ATTEMPTS * (handler.CONNECT_SECONDS + handler.READ_SECONDS) < 20
