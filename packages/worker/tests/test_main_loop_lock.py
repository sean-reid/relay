"""relay-worker's commands against the store-wide loop lock, through `relay_worker.main.main`."""

import contextlib
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from loop_harness import Machine
from loop_harness import machine as machine
from loop_harness import submit as submit
from loop_harness import two_runs as two_runs

from relay_controller.checks import LOCAL
from relay_controller.environments import Sandboxes
from relay_store.backend import Backend, file_backend
from relay_store.errors import StoreUnavailableError
from relay_store.loop_lock import Held, Holder, LoopLock, new_holder
from relay_store.loop_lock_hold import EXPIRED, TAKEN_OVER, TTL
from relay_worker import loop_main
from relay_worker.loop_main import STORE_HELD
from relay_worker.main import main

FIXED = "another loop is already working this store: "


class Switch:
    """The store's lock, failing every renewal while `away`."""

    def __init__(self, lock: LoopLock) -> None:
        self.lock = lock
        self.away = False

    def take(self, holder: Holder, at: datetime, ttl: timedelta, exclusive: bool = False) -> Held:
        return self.lock.take(holder, at, ttl, exclusive)

    def renew(self, held: Held, at: datetime, ttl: timedelta) -> Held:
        if self.away:
            raise StoreUnavailableError("the table could not be read")
        return self.lock.renew(held, at, ttl)

    def release(self, held: Held) -> None:
        self.lock.release(held)


@dataclasses.dataclass
class Cli:
    machine: Machine
    switch: Switch

    @property
    def lock(self) -> LoopLock:
        return self.switch.lock

    def other_loop(self, now: datetime | None = None) -> Holder:
        now = now or self.machine.clock()
        holder = new_holder(now).model_copy(update={"host": "other-machine"})
        self.lock.take(holder, now, TTL)
        return holder

    def loop(self) -> int:
        return main(["loop", "--store", str(self.machine.store.root), "--month-limit-usd", "50"])


@pytest.fixture
def cli(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> Cli:
    backend = file_backend(machine.store.root)
    switch = Switch(backend.loop_lock)
    held = dataclasses.replace(backend, loop_lock=switch)
    monkeypatch.setattr("relay_worker.main.open_backend", lambda store: held)
    real = loop_main.work_loop

    def work(backend: Backend, **options: Any) -> int:
        return real(
            backend,
            **{
                **options,
                "clock": machine.clock,
                "sleep": machine.clock.sleep,
                "sandboxes": Sandboxes(machine.sandbox),
                "runner": LOCAL,
                "warn": machine.said.append,
                "api_base": machine.api_base,
                "once": True,
                "max_concurrent": 1,
            },
        )

    monkeypatch.setattr("relay_worker.main.work_loop", work)
    return Cli(machine, switch)


def test_a_loop_against_a_held_lock_exits_with_the_held_status_and_says_who(
    cli: Cli, submit: Callable[..., str]
) -> None:
    submit("one")
    holder = cli.other_loop()
    assert cli.loop() == STORE_HELD == 11
    assert cli.machine.said[-1].startswith(f"{FIXED}{holder.host}, started ")
    assert cli.machine.sandbox.calls == []


def test_a_loop_taken_over_exits_with_four(cli: Cli, two_runs: tuple[str, str]) -> None:
    def taken_over(call: dict[str, Any]) -> None:
        cli.machine.clock.jump(TTL + timedelta(seconds=1))
        cli.other_loop()

    cli.machine.before_post = taken_over
    assert cli.loop() == TAKEN_OVER == 4
    assert len(cli.machine.worked()) == 1


def test_a_loop_that_could_not_renew_within_the_ttl_exits_with_five(
    cli: Cli, two_runs: tuple[str, str]
) -> None:
    def away(call: dict[str, Any]) -> None:
        cli.switch.away = True
        cli.machine.clock.jump(TTL + timedelta(seconds=1))

    cli.machine.before_post = away
    assert cli.loop() == EXPIRED == 5
    assert len(cli.machine.worked()) == 1


def test_a_loop_that_finishes_exits_with_zero_and_gives_the_lock_up(
    cli: Cli, submit: Callable[..., str]
) -> None:
    submit("one")
    assert cli.loop() == 0
    assert cli.other_loop().id


@pytest.fixture
def one_shot(monkeypatch: pytest.MonkeyPatch, submit: Callable[..., str]) -> str:
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setattr("relay_worker.run.bind_address", lambda: "127.0.0.1")
    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "relay-python:test")

    @contextlib.contextmanager
    def serving(**options: Any) -> Iterator[Any]:
        yield type("Gateway", (), {"seed": lambda self, scope, nanos: None})()

    monkeypatch.setattr("relay_worker.run.serving", serving)
    return submit("one")


def test_a_run_against_a_held_lock_exits_with_two_and_says_who(
    cli: Cli, one_shot: str, capsys: pytest.CaptureFixture[str]
) -> None:
    holder = cli.other_loop(datetime.now(UTC))
    argv = ["run", one_shot, "--store", str(cli.machine.store.root), "--month-limit-usd", "50"]
    assert main(argv) == 2
    error = capsys.readouterr().err.strip()
    assert error.startswith(f"{FIXED}{holder.host}, started ")
    assert "loop:" not in error
