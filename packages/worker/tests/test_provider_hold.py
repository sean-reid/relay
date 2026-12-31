"""The provider probe and the hold it drives, alone and through the loop against the fake provider."""

import json
import logging
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import cycles, mid_machine, mid_submitter, notices, questions
from loop_harness import KEY, Machine, ask, states
from scripted import ScriptedSandbox

from relay_controller.holds import Hold
from relay_controller.notices import Notice
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_gateway import provider_relay
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.runtime import AWAY, DENIED, REFUSED
from relay_gateway.serve import free_port
from relay_store.local import LocalStore
from relay_worker.loop_holds import FIRST_WAIT, LONGEST_WAIT
from relay_worker.provider_hold import (
    AWAY_REASON,
    CAP_REASON,
    DENIED_REASON,
    LIMIT_REASON,
    PROBE_SECONDS,
    REFUSED_REASON,
    ProviderHold,
    provider_probe,
)

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
LIMIT = Decimal("50")


class Provider:
    """What the probe finds, and how often it was asked."""

    def __init__(self) -> None:
        self.fault: str | None = AWAY
        self.asked = 0

    def __call__(self) -> str | None:
        self.asked += 1
        return self.fault


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


@pytest.fixture
def run(store: LocalStore, submit_one: Any) -> RunRecord:
    return store.run(submit_one())


def test_nothing_is_asked_while_attempts_work(run: RunRecord) -> None:
    provider, heard = Provider(), Heard()
    hold = ProviderHold(heard, provider, lambda line: None)
    for number in range(20):
        assert hold(run, T0 + timedelta(seconds=number * 15)) is None
    assert provider.asked == 0
    assert heard.notices == []


def test_after_a_failed_attempt_the_wait_doubles_to_five_minutes_and_the_owner_hears_once(
    run: RunRecord,
) -> None:
    provider, heard, said = Provider(), Heard(), list[str]()
    hold = ProviderHold(heard, provider, said.append)
    hold.failed()
    now, waits = T0, []
    for _ in range(8):
        held = hold(run, now)
        assert held is not None
        assert held.reason == AWAY_REASON
        waits.append(held.until - now)
        assert hold(run, now + timedelta(seconds=1)) == held
        now = held.until
    assert waits[:3] == [FIRST_WAIT, FIRST_WAIT * 2, FIRST_WAIT * 4]
    assert max(waits) == waits[-1] == LONGEST_WAIT
    assert provider.asked == 8
    assert [(n.run_id, n.task_id, n.reason, n.count) for n in heard.notices] == [
        (run.run_id, "", AWAY_REASON, 1)
    ]
    assert said == [f"loop: {AWAY_REASON}"]


def test_a_probe_that_succeeds_ends_the_hold_and_a_second_outage_is_a_new_notice(
    run: RunRecord,
) -> None:
    provider, heard, said = Provider(), Heard(), list[str]()
    hold = ProviderHold(heard, provider, said.append)
    hold.failed()
    first = hold(run, T0)
    assert first is not None
    provider.fault = None
    assert hold(run, first.until) is None
    assert said[-1] == "loop: the provider answers again"
    assert hold(run, first.until + timedelta(minutes=1)) is None
    assert provider.asked == 2
    hold.failed()
    provider.fault = AWAY
    again = hold(run, first.until + timedelta(minutes=2))
    assert again == Hold(AWAY_REASON, first.until + timedelta(minutes=2) + FIRST_WAIT)
    assert len(heard.notices) == 2


def test_a_refused_key_is_probed_at_the_five_minute_cap_with_its_own_notice(
    run: RunRecord,
) -> None:
    provider, heard = Provider(), Heard()
    provider.fault = REFUSED
    hold = ProviderHold(heard, provider, lambda line: None)
    hold.failed()
    now = T0
    for _ in range(4):
        held = hold(run, now)
        assert held == Hold(REFUSED_REASON, now + LONGEST_WAIT)
        now = held.until
    assert [n.reason for n in heard.notices] == [REFUSED_REASON]
    assert "the provider refused the key as revoked" in heard.notices[0].reason


def test_a_denied_key_is_probed_at_the_five_minute_cap_and_its_notice_names_the_access(
    run: RunRecord,
) -> None:
    provider, heard = Provider(), Heard()
    provider.fault = DENIED
    hold = ProviderHold(heard, provider, lambda line: None)
    hold.failed()
    now = T0
    for _ in range(3):
        held = hold(run, now)
        assert held == Hold(DENIED_REASON, now + LONGEST_WAIT)
        now = held.until
    assert [n.reason for n in heard.notices] == [DENIED_REASON]
    assert "access" in DENIED_REASON


def test_an_outage_that_becomes_a_refused_key_is_announced_again(run: RunRecord) -> None:
    provider, heard = Provider(), Heard()
    hold = ProviderHold(heard, provider, lambda line: None)
    hold.failed()
    first = hold(run, T0)
    assert first is not None
    provider.fault = REFUSED
    hold(run, first.until)
    assert [n.reason for n in heard.notices] == [AWAY_REASON, REFUSED_REASON]


def test_a_run_in_verifying_is_not_held_because_its_checks_do_not_use_the_provider(
    run: RunRecord,
) -> None:
    provider = Provider()
    hold = ProviderHold(Heard(), provider, lambda line: None)
    hold.failed()
    verifying = run.model_copy(update={"state": RunState.VERIFYING})
    assert hold(verifying, T0) is None
    assert provider.asked == 0
    assert hold(run, T0) is not None


def test_a_notice_that_cannot_be_delivered_does_not_stop_the_hold(run: RunRecord) -> None:
    class Broken:
        def notify(self, notice: Notice) -> None:
            raise OSError("disk full")

    said: list[str] = []
    hold = ProviderHold(Broken(), Provider(), said.append)
    hold.failed()
    assert hold(run, T0) is not None
    assert said[-1] == "loop: the notice was not delivered (OSError)"


def probe_against(fake: tuple[FakeUpstream, str]) -> Any:
    fake[0].requests.clear()
    fake[0].failing = None
    return provider_probe(fake[1])


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    return KEY


def test_the_probe_lists_one_model_and_sends_no_completion(
    upstream: tuple[FakeUpstream, str], key: str, caplog: pytest.LogCaptureFixture
) -> None:
    fake = upstream[0]
    probe = probe_against(upstream)
    with caplog.at_level(logging.DEBUG):
        assert probe() is None
    (sent,) = fake.requests
    assert (sent["path"], sent["query"], sent["body"]) == ("/v1/models", "limit=1", {})
    assert key in sent["headers"].values() or f"Bearer {key}" in sent["headers"].values()
    assert fake.sent("/v1/messages") == []
    assert fake.sent("/v1/messages/count_tokens") == []
    assert key not in caplog.text


@pytest.mark.parametrize(
    ("failing", "found"),
    [
        ((401, "authentication_error"), REFUSED),
        ((403, "permission_error"), DENIED),
        ((500, "api_error"), AWAY),
        ((529, "overloaded_error"), AWAY),
        ((429, "rate_limit_error"), AWAY),
        ((404, "not_found_error"), None),
    ],
)
def test_the_probe_tells_a_refused_key_from_a_provider_that_is_away(
    upstream: tuple[FakeUpstream, str], key: str, failing: tuple[int, str], found: str | None
) -> None:
    probe = probe_against(upstream)
    upstream[0].failing = failing
    try:
        assert probe() == found
    finally:
        upstream[0].failing = None


def test_a_refused_connection_is_away_and_a_silent_provider_ends_at_five_seconds(
    key: str,
) -> None:
    assert provider_probe(f"http://127.0.0.1:{free_port()}")() == AWAY
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        started = time.monotonic()
        assert provider_probe(f"http://127.0.0.1:{silent.getsockname()[1]}")() == AWAY
        assert PROBE_SECONDS <= time.monotonic() - started < PROBE_SECONDS + 3


def test_a_provider_that_drips_its_answer_is_cut_off_at_five_seconds_in_all(key: str) -> None:
    stop = threading.Event()

    def serve(listener: socket.socket) -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            head = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 9999\r\n\r\n"
            )
            connection.sendall(head)
            while not stop.is_set():
                try:
                    connection.sendall(b" ")
                except OSError:
                    return
                stop.wait(1)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        thread = threading.Thread(target=serve, args=(listener,), daemon=True)
        thread.start()
        started = time.monotonic()
        found = provider_probe(f"http://127.0.0.1:{listener.getsockname()[1]}")()
        elapsed = time.monotonic() - started
        stop.set()
    assert found == AWAY
    assert PROBE_SECONDS <= elapsed < PROBE_SECONDS + 2


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    upstream[0].failing = None
    return mid_machine(store, upstream, monkeypatch)


@pytest.fixture
def three(tmp_path: Path, store: LocalStore) -> tuple[str, str, str]:
    submit = mid_submitter(tmp_path, store)
    return submit("one"), submit("two"), submit("three")


def heard(machine: Machine) -> list[str]:
    reasons = [n["reason"] for n in notices(machine)]
    known = (AWAY_REASON, REFUSED_REASON, DENIED_REASON, CAP_REASON, LIMIT_REASON)
    return [r for r in reasons if r in known]


def secret_free(machine: Machine) -> bool:
    heard = "\n".join(machine.said) + str(notices(machine))
    return KEY not in heard


def test_with_the_provider_failing_every_attempt_no_attempt_starts_after_the_first(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    fake = machine.fake
    seen: dict[str, Any] = {}

    def each(number: int) -> None:
        if number == 11:
            seen.update(
                worked=len(machine.worked()),
                messages=len(fake.sent("/v1/messages")),
                probes=fake.sent("/v1/models"),
                heard=heard(machine),
                quiet=secret_free(machine),
            )
        if number == 12:
            fake.failing = None

    fake.failing = (500, "api_error")
    cycles(machine, 30, each, month_limit_usd=LIMIT)
    assert (seen["worked"], seen["messages"]) == (1, 1)
    assert 1 <= len(seen["probes"]) <= 7
    assert all(entry["body"] == {} for entry in seen["probes"])
    assert seen["heard"] == [AWAY_REASON]
    assert seen["quiet"]
    assert states(machine, *three) == [RunState.PUBLISHING] * 3
    assert len(machine.worked()) == 4
    assert any("the provider answers again" in line for line in machine.said)
    assert heard(machine) == [AWAY_REASON]
    assert questions(machine, *three) == []


def test_a_refused_key_holds_with_its_own_notice_and_keeps_probing_at_five_minutes(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    fake = machine.fake
    fake.failing = (401, "authentication_error")
    cycles(machine, 20, month_limit_usd=LIMIT)
    assert len(machine.worked()) == 1
    assert heard(machine) == [REFUSED_REASON]
    assert 2 <= len(fake.sent("/v1/models")) <= 5
    assert secret_free(machine)


def test_a_provider_that_cannot_be_reached_holds_every_run(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    dead = f"http://127.0.0.1:{free_port()}"
    cycles(machine, 10, month_limit_usd=LIMIT, api_base=dead)
    assert len(machine.worked()) == 1
    assert machine.fake.requests == []
    assert heard(machine) == [AWAY_REASON]
    assert secret_free(machine)
    assert questions(machine, *three) == []


def test_a_healthy_provider_is_never_probed(machine: Machine, three: tuple[str, str, str]) -> None:
    cycles(machine, 20, month_limit_usd=LIMIT)
    assert machine.fake.sent("/v1/models") == []
    assert states(machine, *three) == [RunState.PUBLISHING] * 3
    assert len(machine.clock.slept) == 20


def _ending_badly_after(machine: Machine, *failing: Any, keep: bool = False) -> ScriptedSandbox:
    """A sandbox that asks the gateway once per entry, the provider failing as the entry says
    (None for answering), and then ends with an error and no result."""

    def behave(tree: Path, out: Path) -> int | None:
        call = machine.sandbox.calls[-1]
        assigned = json.loads(call["files"]["assignment.json"])
        base = f"http://127.0.0.1:{call['gateway_port']}"
        for step in failing:
            machine.fake.failing = step() if callable(step) else step
            ask(base, call["token"], 1000, assigned["model"])
        if not keep:
            machine.fake.failing = None
        session = {"turns": 1, "subtype": "success", "is_error": True, "errors": ["failed"]}
        (out / "session.json").write_text(json.dumps(session))
        return 1

    return ScriptedSandbox(behave)


def test_a_429_the_attempt_got_past_arms_no_hold(
    machine: Machine, three: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider_relay, "TOTAL_WAIT", 0)
    machine.sandbox = _ending_badly_after(machine, (429, "rate_limit_error"), None)
    cycles(machine, 4, month_limit_usd=LIMIT)
    assert machine.worked()
    assert heard(machine) == []
    assert machine.fake.sent("/v1/models") == []


def test_a_429_that_ended_the_attempt_arms_the_hold(
    machine: Machine, three: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider_relay, "TOTAL_WAIT", 0)
    machine.sandbox = _ending_badly_after(machine, (429, "rate_limit_error"))
    cycles(machine, 4, month_limit_usd=LIMIT)
    assert machine.fake.sent("/v1/models")


NO_PERMISSION = "Your API key does not have permission to use the specified resource."
MODEL = "claude-sonnet-5-5"


def test_a_403_for_one_models_access_holds_no_run_through_several_attempts(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    fake = machine.fake
    fake.denied = {MODEL: NO_PERMISSION}
    machine.sandbox = _ending_badly_after(machine, None)
    cycles(machine, 12, month_limit_usd=LIMIT)
    assert heard(machine) == []
    assert len(machine.worked()) > 1
    assert len(fake.sent("/v1/models")) == len(machine.worked())
    assert all(entry["body"] == {} for entry in fake.sent("/v1/models"))
    reasons = [a.detail for run in three for a in machine.store.attempts(run, "api")]
    assert reasons
    assert all(
        f"the provider denied the key access to {MODEL}: {NO_PERMISSION}" in reason
        for reason in reasons
    )
    assert not any("refused the worker's key" in reason for reason in reasons)
    assert secret_free(machine)


def test_a_key_the_provider_denies_holds_once_and_a_denied_model_after_it_never_holds_again(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    fake = machine.fake
    seen: dict[str, Any] = {}

    def each(number: int) -> None:
        if number == 8:
            seen["held"] = heard(machine)
            seen["asked"] = len(fake.sent("/v1/models"))
            fake.failing = None
            fake.denied = {MODEL: NO_PERMISSION}
        if number == 9:
            seen["worked"] = len(machine.worked())

    fake.failing = (403, "permission_error", NO_PERMISSION)
    cycles(machine, 40, each, month_limit_usd=LIMIT)
    assert seen["held"] == [DENIED_REASON]
    assert seen["asked"] >= 1
    assert len(machine.worked()) > seen["worked"]
    assert heard(machine) == [DENIED_REASON]
    assert any("the provider answers again" in line for line in machine.said)


def test_a_hold_that_clears_and_a_denial_that_probes_clean_never_loop_over_several_cycles(
    run: RunRecord,
) -> None:
    provider, heard = Provider(), Heard()
    said: list[str] = []
    hold = ProviderHold(heard, provider, said.append)
    now = T0
    for cycle in range(5):
        provider.fault = DENIED
        hold.failed()
        held = hold(run, now)
        assert held == Hold(DENIED_REASON, now + LONGEST_WAIT)
        provider.fault = None
        now = held.until
        assert hold(run, now) is None
        for _ in range(3):
            hold.failed()
            asked = provider.asked
            assert hold(run, now) is None
            assert provider.asked == asked + 1
            now += timedelta(seconds=60)
        assert hold(run, now) is None
        assert len(heard.notices) == cycle + 1
    assert {n.reason for n in heard.notices} == {DENIED_REASON}
    assert said.count("loop: the provider answers again") == 5


SPEND_CAP_KIND = "spend_cap"
SPEND_CAP = (
    429,
    "rate_limit_error",
    "You have reached your API usage limits: access resumes on the first of the month.",
    {"error_code": "enforced_spend_limit_reached"},
)
OWNER_SPEND_LIMIT = (
    400,
    "invalid_request_error",
    "You have reached your specified workspace API usage limits. You will regain access soon.",
)


@pytest.mark.parametrize(
    ("failing", "reason"), [(SPEND_CAP, CAP_REASON), (OWNER_SPEND_LIMIT, LIMIT_REASON)]
)
def test_a_spend_limit_holds_the_runs_with_its_own_notice_asks_again_and_lifts_when_it_is_raised(
    machine: Machine, three: tuple[str, str, str], failing: tuple[Any, ...], reason: str
) -> None:
    limit: list[Any] = [failing]
    machine.sandbox = _ending_badly_after(machine, lambda: limit[0])
    seen: dict[str, Any] = {}

    def each(number: int) -> None:
        if number == 14:
            seen["worked"] = len(machine.worked())
            seen["heard"] = heard(machine)
            limit[0] = None

    cycles(machine, 40, each, month_limit_usd=LIMIT)
    assert seen["heard"] == [reason]
    assert seen["worked"] == 3
    assert machine.fake.sent("/v1/models") == []
    assert len(machine.worked()) > seen["worked"]
    assert heard(machine) == [reason]
    assert secret_free(machine)


def test_an_attempt_that_met_the_spend_cap_is_cut_off_and_not_counted(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    machine.sandbox = _ending_badly_after(machine, SPEND_CAP)
    cycles(machine, 30, month_limit_usd=LIMIT)
    details = [a.detail for run in three for a in machine.store.attempts(run, "api")]
    assert details
    assert all(
        d.startswith("the worker was cut off by an outage: the provider's spend limit")
        for d in details
    )
    assert all(SPEND_CAP[2] in d for d in details)
    assert heard(machine) == [CAP_REASON]
    tasks = [t for run in three for t in machine.store.tasks(run) if t.task_id == "api"]
    assert tasks
    assert TaskState.FAILED not in {t.state for t in tasks}


def test_a_key_the_provider_denies_everywhere_ends_no_task_however_long_it_lasts(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    key_wide = (403, "permission_error", NO_PERMISSION)
    machine.sandbox = _ending_badly_after(machine, key_wide, keep=True)
    for _ in range(8):
        machine.clock.jump(timedelta(hours=2))
        machine.run(month_limit_usd=LIMIT)
    tasks = [t for run in three for t in machine.store.tasks(run) if t.task_id == "api"]
    assert tasks
    assert TaskState.FAILED not in {t.state for t in tasks}
    attempts = [a for run in three for a in machine.store.attempts(run, "api")]
    assert len(attempts) == len(machine.worked()) == 8
    assert len(machine.fake.sent("/v1/models")) == len(attempts)
    assert all(a.detail.startswith("the worker was cut off by an outage") for a in attempts)
    assert all(NO_PERMISSION in a.detail for a in attempts)


def test_a_spend_limit_reached_again_after_work_went_through_is_told_again(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    limit: list[Any] = [SPEND_CAP]
    machine.sandbox = _ending_badly_after(machine, lambda: limit[0])
    seen: dict[str, Any] = {}

    def each(number: int) -> None:
        if number == 14:
            seen["first"] = heard(machine)
            limit[0] = None
            machine.clock.jump(timedelta(hours=2))
        if number == 16:
            seen["between"] = heard(machine)
            seen["worked"] = len(machine.worked())
            limit[0] = SPEND_CAP
            machine.clock.jump(timedelta(hours=2))

    cycles(machine, 50, each, month_limit_usd=LIMIT)
    assert seen["first"] == [CAP_REASON]
    assert seen["between"] == [CAP_REASON]
    assert len(machine.worked()) > seen["worked"]
    assert heard(machine) == [CAP_REASON, CAP_REASON]


def test_a_limit_told_during_a_hold_neither_restarts_it_nor_drops_the_pending_probe(
    run: RunRecord,
) -> None:
    provider, heard = Provider(), Heard()
    hold = ProviderHold(heard, provider, lambda line: None)
    hold.failed()
    first = hold(run, T0)
    assert first == Hold(AWAY_REASON, T0 + FIRST_WAIT)
    hold.limited(SPEND_CAP_KIND)
    assert hold(run, T0 + timedelta(seconds=5)) == first
    provider.fault = None
    asked = provider.asked
    assert hold(run, first.until) is None
    assert provider.asked == asked + 1


def test_a_limit_does_not_drop_a_probe_that_is_waiting(run: RunRecord) -> None:
    provider, heard = Provider(), Heard()
    hold = ProviderHold(heard, provider, lambda line: None)
    hold.failed()
    hold.limited(SPEND_CAP_KIND)
    limited = hold(run, T0)
    assert limited == Hold(CAP_REASON, T0 + LONGEST_WAIT)
    assert provider.asked == 0
    assert hold(run, limited.until) == Hold(AWAY_REASON, limited.until + FIRST_WAIT)
    assert provider.asked == 1


def test_a_denial_asks_nothing_while_a_hold_that_knows_the_key_is_in_force(
    run: RunRecord,
) -> None:
    provider, heard = Provider(), Heard()
    provider.fault = DENIED
    hold = ProviderHold(heard, provider, lambda line: None)
    assert hold.key_denied(run.run_id, T0) is True
    assert provider.asked == 1
    assert hold.key_denied(run.run_id, T0 + timedelta(minutes=1)) is True
    assert provider.asked == 1
    assert hold(run, T0 + timedelta(minutes=1)) == Hold(DENIED_REASON, T0 + LONGEST_WAIT)
    assert provider.asked == 1
    assert [n.reason for n in heard.notices] == [DENIED_REASON]


def test_a_denial_asks_nothing_during_an_away_backoff_and_a_clean_answer_uses_up_the_suspicion(
    run: RunRecord,
) -> None:
    provider = Provider()
    hold = ProviderHold(Heard(), provider, lambda line: None)
    hold.failed()
    assert hold(run, T0) is not None
    assert provider.asked == 1
    assert hold.key_denied(run.run_id, T0 + timedelta(seconds=1)) is False
    assert provider.asked == 1
    provider.fault = None
    assert hold.key_denied(run.run_id, T0 + FIRST_WAIT) is False
    assert provider.asked == 2
    assert hold(run, T0 + FIRST_WAIT) is None
    assert provider.asked == 2


BAD_REQUEST = (
    400,
    "invalid_request_error",
    "prompt is too long: 250000 tokens > 200000 maximum",
)
SERVER_ERROR = (500, "api_error", "Internal server error")


def test_a_standing_cap_with_another_tasks_400s_and_clean_probes_is_told_once_in_an_hour(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    steps = [SPEND_CAP, BAD_REQUEST, SERVER_ERROR]
    calls: list[int] = []

    def step() -> Any:
        calls.append(1)
        return steps[(len(calls) - 1) % len(steps)]

    machine.sandbox = _ending_badly_after(machine, step)
    cycles(machine, 60, month_limit_usd=LIMIT)
    capped = [
        a for run in three for a in machine.store.attempts(run, "api") if "spend limit" in a.detail
    ]
    assert len(capped) >= 3
    assert len(machine.fake.sent("/v1/models")) >= 1
    assert heard(machine) == [CAP_REASON]
