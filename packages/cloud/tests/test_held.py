import os
import signal

import pytest

from relay_cloud.errors import Terminated
from relay_cloud.signals import HELD, Held


def handlers() -> dict[int, object]:
    return {number: signal.getsignal(number) for number in HELD}


def test_the_handlers_are_back_afterwards_and_nothing_stays_blocked() -> None:
    before = handlers()
    with Held():
        assert signal.getsignal(signal.SIGHUP) != before[signal.SIGHUP]
    assert handlers() == before
    assert not set(HELD) & signal.pthread_sigmask(signal.SIG_BLOCK, [])


@pytest.mark.parametrize("number", HELD)
def test_each_signal_is_held_then_raised_after_the_block(number: signal.Signals) -> None:
    before = handlers()
    finished = False
    with Held() as held:
        os.kill(os.getpid(), number)
        finished = True
    assert finished
    assert held.signum == number
    assert handlers() == before
    expected = KeyboardInterrupt if number == signal.SIGINT else Terminated
    with pytest.raises(expected) as raised:
        held.reraise()
    assert raised.value.reported is True  # type: ignore[attr-defined]


def test_a_second_signal_is_ignored_and_only_the_first_is_raised() -> None:
    with Held() as held:
        os.kill(os.getpid(), signal.SIGHUP)
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGTERM)
    with pytest.raises(Terminated) as raised:
        held.reraise()
    assert raised.value.signum == signal.SIGHUP


def test_nothing_is_raised_when_nothing_arrived() -> None:
    with Held() as held:
        pass
    held.reraise()
    assert held.signum is None


def test_off_the_main_thread_nothing_is_held_and_nothing_breaks() -> None:
    import threading

    seen: dict[str, object] = {}

    def work() -> None:
        with Held() as held:
            seen["signum"] = held.signum
        held.reraise()
        seen["done"] = True

    thread = threading.Thread(target=work)
    thread.start()
    thread.join(10)
    assert seen == {"signum": None, "done": True}
    assert not set(HELD) & signal.pthread_sigmask(signal.SIG_BLOCK, [])
