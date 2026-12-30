import json
import logging
import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pushover_server import Reply, Server
from pushover_server import pushover as pushover
from recording_channel import RecordingChannel

from relay_controller.channel_factory import channel_from_settings
from relay_controller.channels import ChannelError, PushoverChannel
from relay_controller.fan_out import FanOut
from relay_controller.messages import Ident, Kind, Message, compose, run_key
from relay_controller.ntfy_channel import NtfyChannel
from relay_domain.states import RunState
from relay_store import envfile

TOPIC = "octo-example-topic-0123"
TOKEN = "tk_" + "a" * 29
RUN = Ident("0194f5a0-0000-7000-8000-000000000001")
WHEN = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
ACCEPTED = Reply(body='{"id":"abc123","event":"message"}')


def failed_run() -> Message:
    return compose(
        Kind.RUN_FAILED,
        run_key(RUN, RunState.FAILED),
        project=Ident("octo-example"),
        run_id=RUN,
        state=RunState.FAILED,
        at=WHEN,
    )


def test_the_factory_channel_publishes_one_json_document_to_the_server_root(
    pushover: Server,
) -> None:
    pushover.reply = ACCEPTED
    channel = channel_from_settings(
        {
            "RELAY_NTFY_TOPIC": TOPIC,
            "RELAY_NTFY_URL": pushover.base_url,
            "RELAY_NTFY_TOKEN": TOKEN,
            "RELAY_DASHBOARD_URL": "https://dash.example",
        }
    )
    assert isinstance(channel, NtfyChannel)
    message = failed_run()
    channel.send(message)
    (seen,) = pushover.seen
    assert (seen.method, seen.path) == ("POST", "/")
    assert seen.headers["content-type"] == "application/json"
    assert seen.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(seen.raw) == {
        "topic": TOPIC,
        "title": message.title,
        "message": message.body,
        "priority": 4 if message.urgent else 3,
        "click": f"https://dash.example{message.link}",
    }


@pytest.fixture(autouse=True)
def no_default_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Settings given as a mapping name no env file, so the default one must not be read."""
    monkeypatch.setattr(envfile, "default_path", lambda: tmp_path / "no-env")


def test_without_a_token_no_authorization_is_sent(pushover: Server) -> None:
    pushover.reply = ACCEPTED
    NtfyChannel(TOPIC, url=pushover.base_url).send(failed_run())
    assert "authorization" not in pushover.seen[0].headers


@pytest.mark.parametrize(
    ("reply", "permanent", "wait"),
    [
        (Reply(status=429, headers={"Retry-After": "40"}), False, 40.0),
        (Reply(status=403), True, None),
        (Reply(status=302, headers={"Location": "/elsewhere"}), True, None),
        (Reply(delay=1.0), False, None),
    ],
)
def test_a_failed_publish_is_one_request_and_names_no_secret(
    pushover: Server,
    caplog: pytest.LogCaptureFixture,
    reply: Reply,
    permanent: bool,
    wait: float | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    pushover.reply = reply
    channel = NtfyChannel(TOPIC, url=pushover.base_url, token=TOKEN, timeout=0.3)
    with pytest.raises(ChannelError) as failed:
        channel.send(failed_run())
    assert (failed.value.permanent, failed.value.retry_after) == (permanent, wait)
    assert len(pushover.seen) == 1
    trace = failed.value.__traceback__
    held: list[str] = []
    while trace is not None:
        if trace.tb_frame.f_code.co_filename != __file__:
            held.extend(repr(value) for value in trace.tb_frame.f_locals.values())
        trace = trace.tb_next
    assert failed.value.__context__ is None
    shown = f"{failed.value} {failed.value.__cause__} {channel!r} {caplog.text} {held}"
    assert TOKEN not in shown
    assert TOPIC not in f"{failed.value} {channel!r} {held}"


def test_a_server_that_is_not_there_may_pass() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{taken.getsockname()[1]}"
    with pytest.raises(ChannelError, match="ntfy could not be reached"):
        NtfyChannel(TOPIC, url=url).send(failed_run())


class Sink(RecordingChannel):
    def __init__(self, *failures: ChannelError) -> None:
        super().__init__(list(failures))
        self.tries = 0

    def send(self, message: Message) -> None:
        self.tries += 1
        super().send(message)


def refused(**kwargs: object) -> ChannelError:
    return ChannelError("no", **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("permanent", [True, False])
def test_a_send_succeeds_when_any_sink_accepts(permanent: bool) -> None:
    said: list[str] = []
    bad, good = Sink(refused(permanent=permanent)), Sink()
    FanOut([("a", bad), ("b", good)], said.append).send(failed_run())
    assert len(good.sent) == 1
    assert said == ["loop: one service did not take a notification: no"]


def test_only_refusals_from_every_sink_are_permanent() -> None:
    sinks = [("a", Sink(refused(permanent=True))), ("b", Sink(refused(permanent=True)))]
    with pytest.raises(ChannelError) as failed:
        FanOut(sinks).send(failed_run())
    assert failed.value.permanent


def test_a_mixed_failure_may_pass_and_asks_for_the_longest_wait() -> None:
    sinks = [
        ("a", Sink(refused(permanent=True))),
        ("b", Sink(refused(retry_after=30.0))),
        ("c", Sink(refused(retry_after=90.0))),
        ("d", Sink(refused())),
    ]
    with pytest.raises(ChannelError) as failed:
        FanOut(sinks).send(failed_run())
    assert (failed.value.permanent, failed.value.retry_after) == (False, 90.0)


def test_a_sink_that_accepted_a_message_is_not_sent_it_again() -> None:
    good, bad = Sink(), Sink(refused())
    channel = FanOut([("a", good), ("b", bad)])
    channel.send(failed_run())
    channel.send(failed_run())
    assert (good.tries, bad.tries) == (1, 2)
    assert len(bad.sent) == 1


def test_a_retry_after_every_sink_failed_goes_to_every_sink_again() -> None:
    first, second = Sink(refused()), Sink(refused())
    channel = FanOut([("a", first), ("b", second)])
    with pytest.raises(ChannelError):
        channel.send(failed_run())
    channel.send(failed_run())
    assert (first.tries, second.tries) == (2, 2)


def test_both_services_configured_make_a_fan_out_and_neither_makes_none() -> None:
    assert channel_from_settings({}) is None
    pushed = {"PUSHOVER_API_TOKEN": "t", "PUSHOVER_USER_KEY": "u"}
    assert isinstance(channel_from_settings(pushed), PushoverChannel)
    both = channel_from_settings({**pushed, "RELAY_NTFY_TOPIC": TOPIC})
    assert repr(both) == "FanOut(Pushover, ntfy)"


def stored(path: Path, text: str, mode: int = 0o600) -> dict[str, str]:
    path.write_text(text)
    path.chmod(mode)
    return {"RELAY_ENV_FILE": str(path)}


def test_the_factory_reads_the_topic_from_the_env_file_and_the_environment_wins(
    tmp_path: Path, pushover: Server
) -> None:
    pushover.reply = ACCEPTED
    env = stored(
        tmp_path / "env", f"RELAY_NTFY_TOPIC={TOPIC}\nRELAY_NTFY_URL={pushover.base_url}\n"
    )
    channel = channel_from_settings(env)
    assert channel is not None
    channel.send(failed_run())
    other = channel_from_settings({**env, "RELAY_NTFY_TOPIC": "b" * 22})
    assert other is not None
    other.send(failed_run())
    assert [json.loads(seen.raw)["topic"] for seen in pushover.seen] == [TOPIC, "b" * 22]


@pytest.mark.parametrize(
    "line", [f"RELAY_NTFY_TOPIC={TOPIC}", f"RELAY_NTFY_TOKEN={TOKEN}"], ids=["topic", "token"]
)
def test_an_env_file_with_a_secret_that_others_can_read_is_refused(
    tmp_path: Path, line: str
) -> None:
    env = stored(tmp_path / "env", line + "\n", 0o644)
    with pytest.raises(ValueError, match="chmod 600") as failed:
        channel_from_settings(env)
    assert line.partition("=")[2] not in str(failed.value)


@pytest.mark.parametrize(
    "settings",
    [
        {"RELAY_NTFY_TOPIC": "short"},
        {"RELAY_NTFY_TOPIC": TOPIC, "RELAY_NTFY_URL": "http://ntfy.example"},
        {"RELAY_NTFY_TOPIC": TOPIC, "RELAY_NTFY_TOKEN": "tk_a b"},
    ],
)
def test_the_factory_refuses_a_bad_setting(settings: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="RELAY_NTFY"):
        channel_from_settings(settings)
