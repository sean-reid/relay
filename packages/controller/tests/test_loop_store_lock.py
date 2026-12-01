"""relay-controller loop against the store-wide loop lock."""

from datetime import UTC, datetime
from typing import Any

import pytest
from loop_support import Shop
from slice_support import SLICE

from relay_controller.loop import run_loop
from relay_controller.main import main
from relay_store.backend import file_backend
from relay_store.errors import LoopLockHeldError
from relay_store.loop_lock import Held, LoopLock, new_holder
from relay_store.loop_lock_hold import TTL, when


def take_as_another(lock: LoopLock) -> Held:
    now = datetime.now(UTC)
    return lock.take(new_holder(now), now, TTL)


ARGV = ["loop", "--script", str(SLICE / "script.json"), "--once"]


def test_a_loop_is_refused_while_another_machine_holds_the_store_lock(
    shop: Shop, capsys: pytest.CaptureFixture[str]
) -> None:
    shop.submit("one")
    lock = file_backend(shop.root).loop_lock
    now = datetime.now(UTC)
    other = new_holder(now)
    lock.take(other, now, TTL)
    assert main([*ARGV, "--store", str(shop.root)]) == 2
    error = capsys.readouterr().err
    assert error.strip() == (
        f"another loop is already working this store: {other.host}, started {when(now)}"
    )
    assert "loop:" not in error


def test_a_loop_holds_the_store_lock_while_it_runs_and_gives_it_up_after(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop.submit("one")
    lock = file_backend(shop.root).loop_lock
    during: list[str] = []

    def watched(*args: Any, **named: Any) -> int:
        with pytest.raises(LoopLockHeldError):
            take_as_another(lock)
        during.append("held")
        return run_loop(*args, **named)

    monkeypatch.setattr("relay_controller.loop_main.run_loop", watched)
    assert main([*ARGV, "--store", str(shop.root)]) == 0
    assert during == ["held"]
    assert take_as_another(lock).version == 0


def test_a_loop_that_fails_still_gives_the_store_lock_up(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop.submit("one")

    def broken(*args: Any, **named: Any) -> int:
        raise RuntimeError("the loop failed")

    monkeypatch.setattr("relay_controller.loop_main.run_loop", broken)
    with pytest.raises(RuntimeError, match="the loop failed"):
        main([*ARGV, "--store", str(shop.root)])
    assert take_as_another(file_backend(shop.root).loop_lock).version == 0


def test_a_second_loop_on_the_same_machine_gets_the_store_lock_sentence_and_status_two(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shop.submit("one")
    second: list[int] = []

    def nested(*args: Any, **named: Any) -> int:
        second.append(main([*ARGV, "--store", str(shop.root)]))
        return run_loop(*args, **named)

    monkeypatch.setattr("relay_controller.loop_main.run_loop", nested)
    assert main([*ARGV, "--store", str(shop.root)]) == 0
    assert second == [2]
    sentence = capsys.readouterr().err.strip()
    assert sentence.startswith("another loop is already working this store: ")
    assert " started " in sentence
    assert "another controller loop" not in sentence
