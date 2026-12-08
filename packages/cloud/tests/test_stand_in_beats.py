"""The stand-in's worker goes quiet when a test says so, even in the middle of a beat."""

import threading
from pathlib import Path

import pytest

from stand_in_world import Moto


def test_no_beat_lands_after_beats_is_set_to_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, go_on = threading.Event(), threading.Event()
    landed: list[bool] = []

    def slow_beat(self: Moto) -> None:
        if self.control != tmp_path:
            return  # the session's own server, which beats too
        started.set()
        go_on.wait(10)
        landed.append(self._beats)

    monkeypatch.setattr(Moto, "_beat_for_running_workers", slow_beat)
    moto = Moto(tmp_path / "server.log", tmp_path)
    try:
        assert started.wait(30)
        quiet = threading.Thread(target=lambda: setattr(moto, "beats", False))
        quiet.start()
        quiet.join(0.5)
        assert quiet.is_alive()
        go_on.set()
        quiet.join(10)
        count = len(landed)
        assert all(landed)
        assert not moto._ended.wait(1.5)
        assert len(landed) == count
    finally:
        go_on.set()
        moto.stop()
