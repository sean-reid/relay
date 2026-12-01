import logging
import socket
import threading
import time
import types
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from pushover_server import Reply, Server
from pushover_server import pushover as pushover
from recording_channel import RecordingChannel

from relay_controller.channels import (
    PUSHOVER,
    Channel,
    ChannelError,
    PushoverChannel,
    error_word,
    pushover_from_environment,
)
from relay_controller.messages import (
    Ident,
    Kind,
    Message,
    compose,
    loop_key,
    run_key,
)
from relay_domain.outbox import Failed
from relay_domain.states import RunState
from relay_store.dynamo_outbox import DynamoOutbox
from relay_store.local import LocalStore
from relay_store.local_outbox import LocalOutbox
from relay_store.outbox import OutboxRecords

TOKEN = "azGDORePK8gMaC0QOYAMyEEuzJnyUi"
USER = "uQiRzpo4DXghDmr9QzzfQu27cmVRsG"
RUN = Ident("0194f5a0-0000-7000-8000-000000000001")
WHEN = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
DASHBOARD = "https://relay.example.com"


def hidden(value: object) -> None:
    text = str(value)
    assert TOKEN not in text
    assert USER not in text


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


def stopped() -> Message:
    return compose(Kind.LOOP_STOPPED, loop_key(WHEN), at=WHEN)


def channel(server: Server, **options: object) -> PushoverChannel:
    return PushoverChannel(TOKEN, USER, base_url=server.base_url, dashboard=DASHBOARD, **options)  # type: ignore[arg-type]


def test_a_message_is_one_form_post_to_the_messages_endpoint(pushover: Server) -> None:
    message = failed_run()
    channel(pushover).send(message)
    assert len(pushover.seen) == 1
    seen = pushover.seen[0]
    assert (seen.method, seen.path) == ("POST", "/1/messages.json")
    assert seen.headers["content-type"] == "application/x-www-form-urlencoded"
    assert seen.form == {
        "token": TOKEN,
        "user": USER,
        "title": message.title,
        "message": message.body,
        "priority": "1",
        "url": f"{DASHBOARD}/runs/{RUN}",
        "url_title": "Open in relay",
    }


def test_the_host_is_pushovers_unless_a_loopback_address_is_given() -> None:
    sent: list[str] = []

    def post(url: str, data: object, timeout: float, stop: threading.Event) -> httpx2.Response:
        sent.append(url)
        return httpx2.Response(200, json={"status": 1})

    PushoverChannel(TOKEN, USER, post=post).send(failed_run())
    assert sent == ["https://api.pushover.net/1/messages.json"]
    assert PUSHOVER == "https://api.pushover.net"
    for base in ("https://evil.example.com", "http://api.pushover.net", "http://10.0.0.1:80", ""):
        with pytest.raises(ValueError, match="fixed"):
            PushoverChannel(TOKEN, USER, base_url=base)


def test_the_priority_is_one_for_urgent_zero_otherwise_and_never_two(pushover: Server) -> None:
    sender = channel(pushover)
    for message in (failed_run(), failed_run(urgent=False), failed_run(urgent=True), stopped()):
        sender.send(message)
    assert [seen.form["priority"] for seen in pushover.seen] == ["1", "0", "1", "1"]
    assert "2" not in {seen.form["priority"] for seen in pushover.seen}


def test_a_url_goes_only_when_the_message_has_a_link_and_a_dashboard_is_set(
    pushover: Server,
) -> None:
    linked = failed_run()
    unlinked = Message(
        kind=linked.kind,
        key=linked.key,
        title=linked.title,
        body=linked.body,
        link=None,
        at=WHEN,
        urgent=False,
    )
    channel(pushover).send(unlinked)
    PushoverChannel(TOKEN, USER, base_url=pushover.base_url).send(linked)
    channel(pushover).send(stopped())
    first, second, third = (seen.form for seen in pushover.seen)
    assert not {"url", "url_title"} & first.keys()
    assert not {"url", "url_title"} & second.keys()
    assert third["url"] == f"{DASHBOARD}/"


def test_a_dashboard_that_is_not_https_is_refused() -> None:
    with pytest.raises(ValueError, match="https"):
        PushoverChannel(TOKEN, USER, dashboard="http://relay.example.com")


def test_an_acceptance_returns_and_nothing_is_raised(pushover: Server) -> None:
    pushover.reply = Reply(200, '{"status":1,"request":"5042853c"}')
    channel(pushover).send(failed_run())
    assert len(pushover.seen) == 1


def test_a_compressed_acceptance_is_an_acceptance(pushover: Server) -> None:
    pushover.reply = Reply(gzip=True)
    channel(pushover).send(failed_run())
    assert len(pushover.seen) == 1


def test_a_compressed_refusal_is_permanent(pushover: Server) -> None:
    pushover.reply = Reply(status=400, body='{"status":0}', gzip=True)
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(failed_run())
    assert raised.value.permanent


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_a_client_error_is_permanent_and_leaks_neither_credential(
    pushover: Server, status: int
) -> None:
    pushover.reply = Reply(
        status, f'{{"status":0,"errors":["application token is invalid {TOKEN} {USER}"]}}'
    )
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(failed_run())
    assert (raised.value.permanent, raised.value.retry_after) == (True, None)
    hidden(str(raised.value))
    hidden(repr(raised.value))
    assert str(status) in str(raised.value)


def test_a_rate_limit_is_retryable_and_honours_retry_after(pushover: Server) -> None:
    pushover.reply = Reply(429, "{}", {"Retry-After": "30"})
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(failed_run())
    assert (raised.value.permanent, raised.value.retry_after) == (False, 30.0)


@pytest.mark.parametrize(
    ("status", "headers", "wait"),
    [
        (429, {}, None),
        (429, {"Retry-After": "Fri, 01 Jan 2027 00:00:00 GMT"}, None),
        (429, {"Retry-After": "-5"}, None),
        (429, {"Retry-After": "0"}, None),
        (429, {"Retry-After": "1"}, 1.0),
        (429, {"Retry-After": "3600"}, 3600.0),
        (429, {"Retry-After": "3601"}, None),
        (429, {"Retry-After": "9999999999"}, None),
        (429, {"Retry-After": "99999999999"}, None),
        (500, {}, None),
        (502, {"Retry-After": "7"}, 7.0),
        (503, {"Retry-After": "120"}, 120.0),
    ],
)
def test_a_rate_limit_or_server_error_is_retryable(
    pushover: Server, status: int, headers: dict[str, str], wait: float | None
) -> None:
    pushover.reply = Reply(status, "{}", headers)
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(failed_run())
    assert (raised.value.permanent, raised.value.retry_after) == (False, wait)


@pytest.mark.parametrize("body", ['{"status":0}', "not json", "[]", '{"status":true}', ""])
def test_a_200_that_is_not_an_acceptance_is_retryable_not_a_success(
    pushover: Server, body: str
) -> None:
    pushover.reply = Reply(200, body)
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(failed_run())
    assert (raised.value.permanent, raised.value.retry_after) == (False, None)


def test_a_redirect_is_not_followed_and_is_permanent(pushover: Server) -> None:
    pushover.reply = Reply(302, "", {"Location": f"{pushover.base_url}/elsewhere"})
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(failed_run())
    assert raised.value.permanent
    assert [seen.path for seen in pushover.seen] == ["/1/messages.json"]


def test_a_server_that_drips_a_byte_at_a_time_is_cut_off_at_the_timeout(
    pushover: Server,
) -> None:
    pushover.reply = Reply(drip=0.2)
    started = time.monotonic()
    with pytest.raises(ChannelError, match="in time") as raised:
        channel(pushover, timeout=0.5).send(failed_run())
    assert time.monotonic() - started < 0.5 + 0.4
    assert (raised.value.permanent, raised.value.retry_after) == (False, None)


def test_a_post_stuck_before_any_byte_such_as_a_name_lookup_is_cut_off_too() -> None:
    def stuck(url: str, data: object, timeout: float, stop: threading.Event) -> httpx2.Response:
        stop.wait(3)
        raise httpx2.ConnectError("lookup")

    started = time.monotonic()
    with pytest.raises(ChannelError, match="in time"):
        PushoverChannel(TOKEN, USER, post=stuck, timeout=0.3).send(failed_run())
    assert time.monotonic() - started < 0.7


def test_a_reply_that_never_ends_is_cut_off_at_the_size_limit(pushover: Server) -> None:
    pushover.reply = Reply(body="x" * 200000)
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(failed_run())
    assert (raised.value.permanent, raised.value.retry_after) == (False, None)


def test_a_slow_server_hits_the_timeout_and_is_retryable(pushover: Server) -> None:
    pushover.reply = Reply(delay=1.5)
    started = time.monotonic()
    with pytest.raises(ChannelError) as raised:
        channel(pushover, timeout=0.3).send(failed_run())
    assert time.monotonic() - started < 1.2
    assert (raised.value.permanent, raised.value.retry_after) == (False, None)
    assert "time" in str(raised.value)


def test_a_server_that_is_not_there_is_retryable() -> None:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        port = held.getsockname()[1]
    sender = PushoverChannel(TOKEN, USER, base_url=f"http://127.0.0.1:{port}")
    with pytest.raises(ChannelError) as raised:
        sender.send(failed_run())
    assert (raised.value.permanent, raised.value.retry_after) == (False, None)
    hidden(str(raised.value))


@pytest.mark.parametrize(
    "changes",
    [{"title": "t" * 251}, {"body": "b" * 1025}, {"body": ""}, {"link": "/" + "r" * 600}],
)
def test_a_message_over_the_limits_is_refused_before_anything_is_sent(
    pushover: Server, changes: dict[str, str]
) -> None:
    base = failed_run()
    fields = {
        "kind": base.kind,
        "key": base.key,
        "title": base.title,
        "body": base.body,
        "link": base.link,
        "at": WHEN,
        "urgent": True,
    }
    with pytest.raises(ChannelError) as raised:
        channel(pushover).send(Message(**(fields | changes)))  # type: ignore[arg-type]
    assert raised.value.permanent
    assert pushover.seen == []


def frames(error: BaseException) -> list[str]:
    """The locals of each frame the channel's code left on the error's trace."""
    shown: list[str] = []
    trace: types.TracebackType | None = error.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        if frame.f_globals["__name__"].startswith("relay_controller"):
            shown += [f"{name}={value!r}" for name, value in frame.f_locals.items()]
        trace = trace.tb_next
    return shown


def drive(pushover: Server, caplog: pytest.LogCaptureFixture) -> list[ChannelError]:
    """Every way a send fails, each raised for real."""
    errors: list[ChannelError] = []
    sender = channel(pushover, timeout=0.3)
    for reply in (
        Reply(400, TOKEN + USER),
        Reply(429, "{}", {"Retry-After": "5"}),
        Reply(503),
        Reply(200, "x"),
        Reply(302, "", {"Location": "/x"}),
        Reply(delay=1.0),
        Reply(drip=0.1),
    ):
        pushover.reply = reply
        with pytest.raises(ChannelError) as raised:
            sender.send(failed_run())
        errors.append(raised.value)
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        port = held.getsockname()[1]
    with pytest.raises(ChannelError) as raised:
        PushoverChannel(TOKEN, USER, base_url=f"http://127.0.0.1:{port}").send(failed_run())
    errors.append(raised.value)
    with pytest.raises(ChannelError) as raised:
        sender.send(
            Message(
                kind=Kind.RUN_FAILED,
                key=run_key(RUN, RunState.FAILED),
                title="t" * 251,
                body="b",
                link=None,
                at=WHEN,
                urgent=False,
            )
        )
    errors.append(raised.value)
    return errors


def test_no_error_chains_to_another_and_no_frame_in_its_trace_holds_a_credential(
    pushover: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    errors = drive(pushover, caplog)
    assert len(errors) == 9
    assert all(frames(error) for error in errors)
    for error in errors:
        assert error.__cause__ is None
        assert error.__context__ is None
        hidden([repr(error), str(error), repr(error.args), *frames(error)])
    hidden([record.getMessage() for record in caplog.records])
    hidden([repr(channel(pushover)), str(channel(pushover))])


@pytest.mark.parametrize("store", ["local", "dynamo"])
def test_a_refusal_and_a_failure_that_may_pass_are_stored_with_different_words(
    pushover: Server, tmp_path: Path, request: pytest.FixtureRequest, store: str
) -> None:
    outbox: OutboxRecords
    if store == "local":
        outbox = LocalOutbox(LocalStore(tmp_path / "store"))
    else:
        outbox = DynamoOutbox(request.getfixturevalue("dynamo"))
    words = {}
    for status in (401, 503):
        pushover.reply = Reply(status)
        with pytest.raises(ChannelError) as raised:
            channel(pushover).send(failed_run())
        message = failed_run()
        key = run_key(RUN, RunState.MERGED if status == 401 else RunState.FAILED)
        stored = outbox.record(key, message.kind.value, Failed(error_word(raised.value)), WHEN)
        words[status] = stored.error
        assert getattr(outbox.get(key), "error", None) == stored.error
    assert words == {401: "ChannelRefused", 503: "ChannelError"}


def test_the_environment_builds_a_channel_only_when_both_values_are_there() -> None:
    assert pushover_from_environment({}) is None
    assert pushover_from_environment({"PUSHOVER_API_TOKEN": TOKEN}) is None
    assert pushover_from_environment({"PUSHOVER_USER_KEY": USER}) is None
    assert (
        pushover_from_environment({"PUSHOVER_API_TOKEN": TOKEN, "PUSHOVER_USER_KEY": " "}) is None
    )
    assert pushover_from_environment({"PUSHOVER_API_TOKEN": "", "PUSHOVER_USER_KEY": USER}) is None
    built = pushover_from_environment({"PUSHOVER_API_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER})
    assert isinstance(built, PushoverChannel)
    hidden(repr(built))


def test_the_environment_names_the_dashboard_and_refuses_one_that_is_not_https() -> None:
    env = {"PUSHOVER_API_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER}
    assert pushover_from_environment(env | {"RELAY_DASHBOARD_URL": DASHBOARD}) is not None
    with pytest.raises(ValueError, match="https") as raised:
        pushover_from_environment(env | {"RELAY_DASHBOARD_URL": "http://relay.example.com"})
    hidden(str(raised.value))


def test_a_recording_channel_keeps_what_it_is_sent_and_raises_what_it_is_told_to() -> None:
    recording = RecordingChannel([ChannelError("down", retry_after=5.0)])
    channel: Channel = recording
    with pytest.raises(ChannelError, match="down"):
        channel.send(stopped())
    channel.send(failed_run())
    assert [message.kind for message in recording.sent] == [Kind.RUN_FAILED]
