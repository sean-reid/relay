"""The loop through the real Pushover channel, and the command that builds it."""

from collections.abc import Mapping

import pytest
from loop_support import Shop
from pushover_server import Server
from pushover_server import pushover as pushover
from slice_support import SLICE
from telling_support import asking, start, waiting

import relay_controller.channel_factory as channel_factory
from relay_controller.channels import PushoverChannel, pushover_from_environment
from relay_controller.main import main

BASE = "the dashboard address is https, or http on this machine"


def command(shop: Shop, *more: str) -> list[str]:
    return ["loop", "--script", str(SLICE / "script.json"), "--store", str(shop.root), *more]


def test_a_question_reaches_pushover_at_priority_one_with_its_link(
    shop: Shop, pushover: Server
) -> None:
    channel = PushoverChannel(
        "app-token", "user-key", base_url=pushover.base_url, dashboard="https://relay.example/app"
    )
    asking(shop)
    start(shop, channel)
    run = shop.submit("asks", at=shop.wall())
    shop.until(lambda: waiting(shop, run), channel=channel)
    shop.cycles(5, channel=channel)
    (seen,) = pushover.seen
    (question,) = [q for q in shop.records.questions(run) if q.pending]
    link = f"https://relay.example/app/questions#question-{run}-{question.question_id}"
    assert seen.form["priority"] == "1"
    assert seen.form["url"] == link
    assert seen.form["title"] == "slice-asks: a question is waiting"
    delivery = shop.backend.outbox.get(f"question/{run}/{question.attempt_id}")
    assert delivery is not None
    assert delivery.kind == "question"


@pytest.fixture
def unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PUSHOVER_API_TOKEN", "PUSHOVER_USER_KEY", "RELAY_DASHBOARD_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.usefixtures("unset")
def test_the_command_without_the_variables_runs_as_before(shop: Shop) -> None:
    shop.submit("one")
    assert main(command(shop, "--once")) == 0
    assert not (shop.root / "outbox").exists()


@pytest.mark.usefixtures("unset")
def test_the_command_builds_its_channel_from_the_environment_and_stores_a_cutover(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, pushover: Server
) -> None:
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "app-token")
    monkeypatch.setenv("PUSHOVER_USER_KEY", "user-key")
    monkeypatch.setenv("RELAY_DASHBOARD_URL", "https://relay.example")
    built: list[PushoverChannel] = []

    def aimed_at_the_test_server(env: Mapping[str, str]) -> PushoverChannel | None:
        channel = pushover_from_environment(env)
        if channel is None:
            return None
        local = PushoverChannel(
            env["PUSHOVER_API_TOKEN"],
            env["PUSHOVER_USER_KEY"],
            base_url=pushover.base_url,
            dashboard=env["RELAY_DASHBOARD_URL"],
        )
        built.append(channel)
        return local

    monkeypatch.setattr(channel_factory, "pushover_from_environment", aimed_at_the_test_server)
    assert main(command(shop, "--once")) == 0
    assert len(built) == 1
    assert shop.backend.outbox.cutover() is not None


def test_the_environment_with_both_keys_builds_a_pushover_channel_and_without_them_none() -> None:
    both = {"PUSHOVER_API_TOKEN": "t", "PUSHOVER_USER_KEY": "u"}
    assert isinstance(pushover_from_environment(both), PushoverChannel)
    assert pushover_from_environment({"PUSHOVER_API_TOKEN": "t"}) is None
    assert pushover_from_environment({}) is None


@pytest.mark.usefixtures("unset")
@pytest.mark.parametrize(
    "address", ["http://relay.example", "ftp://relay.example", "https://u:p@relay.example"]
)
def test_a_bad_dashboard_address_is_refused_at_start_in_one_line(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], address: str
) -> None:
    monkeypatch.setenv("RELAY_DASHBOARD_URL", address)
    assert main(command(shop, "--once")) == 2
    assert capsys.readouterr().err.strip().splitlines() == [BASE]
    assert not (shop.root / "loop").exists()


def test_the_help_for_loop_names_the_three_variables(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["loop", "--help"])
    assert stop.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    for name in ("PUSHOVER_API_TOKEN", "PUSHOVER_USER_KEY", "RELAY_DASHBOARD_URL"):
        assert name in text
