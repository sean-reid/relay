"""A signal that arrives while an attempt's record is written goes to the handler the process had."""

import os
import signal
from collections.abc import Iterator
from types import FrameType

import pytest

from relay_worker.sdk_worker import _signals_held


@pytest.fixture(autouse=True)
def restore_handlers() -> Iterator[None]:
    saved = {name: signal.getsignal(name) for name in (signal.SIGINT, signal.SIGTERM)}
    yield
    for name, handler in saved.items():
        signal.signal(name, handler)


def deliver(*signals: signal.Signals) -> None:
    for name in signals:
        os.kill(os.getpid(), name)


def test_the_saved_handler_receives_each_signal_that_arrived_and_nothing_is_raised() -> None:
    heard: list[int] = []
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda number, frame: heard.append(number))
    with _signals_held(redeliver=True):
        deliver(signal.SIGINT, signal.SIGTERM)
        assert heard == []
    assert heard == [signal.SIGINT, signal.SIGTERM]


def test_a_saved_handler_that_raises_raises_once_the_block_has_finished() -> None:
    def terminate(number: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    finished: list[str] = []

    def hold() -> None:
        with _signals_held(redeliver=True):
            deliver(signal.SIGTERM)
            finished.append("record written")

    with pytest.raises(KeyboardInterrupt):
        hold()
    assert finished == ["record written"]


def test_a_default_disposition_raises_as_the_interrupt_does() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    with pytest.raises(KeyboardInterrupt), _signals_held(redeliver=True):
        deliver(signal.SIGTERM)


def test_a_handler_installed_outside_python_is_a_default_and_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = signal.signal

    def outside(number: int, handler: object) -> object:
        previous = real(number, handler)  # type: ignore[arg-type]
        return None if callable(handler) else previous

    monkeypatch.setattr("relay_worker.sdk_worker.signal.signal", outside)
    with pytest.raises(KeyboardInterrupt), _signals_held(redeliver=True):
        deliver(signal.SIGTERM)


def test_an_ignored_signal_stays_ignored() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with _signals_held(redeliver=True):
        deliver(signal.SIGTERM)


def test_without_redelivery_nothing_is_passed_on_and_the_handlers_come_back() -> None:
    heard: list[int] = []

    def handler(number: int, frame: FrameType | None) -> None:
        heard.append(number)

    signal.signal(signal.SIGINT, handler)
    with _signals_held(redeliver=False):
        deliver(signal.SIGINT)
    assert heard == []
    assert signal.getsignal(signal.SIGINT) is handler


def test_an_error_in_the_block_is_not_replaced_by_a_signal() -> None:
    signal.signal(signal.SIGINT, signal.default_int_handler)

    def hold() -> None:
        with _signals_held(redeliver=True):
            deliver(signal.SIGINT)
            raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        hold()
