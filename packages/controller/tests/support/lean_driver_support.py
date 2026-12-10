"""The container driver loaded as a module of this process, for tests that replace its programs."""

import importlib.util
import json
import signal
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

IMAGE = Path(__file__).parents[4] / "images" / "lean" / "relay-lean"


@pytest.fixture
def driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    inputs, outputs = tmp_path / "in", tmp_path / "out"
    inputs.mkdir()
    outputs.mkdir()
    monkeypatch.setenv("RELAY_IN", str(inputs))
    monkeypatch.setenv("RELAY_OUT", str(outputs))
    monkeypatch.syspath_prepend(str(IMAGE))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location("relay_driver_under_test", IMAGE / "driver.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)


def give_targets(driver: ModuleType, names: object) -> None:
    """What the trust step leaves the other two: the target names and the compiled trusted
    modules, here none."""
    (driver.IN / "Targets.json").write_text(json.dumps(names), encoding="utf-8")
    (driver.IN / "trusted-oleans").mkdir(exist_ok=True)
