"""A bad RELAY_EVIDENCE is refused at start-up by both programs."""

from pathlib import Path

import pytest

from relay_controller import main as controller
from relay_worker import main as worker

COMMANDS = [
    ("controller", ["run", "x", "--script", "script.json"]),
    ("controller", ["loop", "--script", "script.json"]),
    ("controller", ["prove", "handoff"]),
    ("worker", ["run", "x", "--month-limit-usd", "1", "--script", "script.json"]),
    ("worker", ["loop", "--month-limit-usd", "1", "--script", "script.json"]),
]


@pytest.mark.parametrize(("program", "argv"), COMMANDS, ids=lambda item: str(item))
def test_a_value_other_than_off_warn_or_enforce_exits_2_naming_the_variable(
    program: str,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "fail")
    monkeypatch.chdir(tmp_path)
    main = controller.main if program == "controller" else worker.main
    assert main(argv) == 2
    assert "RELAY_EVIDENCE='fail' is not one of off, warn, enforce" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["off", "warn", "enforce", ""])
def test_a_valid_value_is_not_refused(
    value: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", value)
    monkeypatch.chdir(tmp_path)
    controller.main(["run", "x", "--script", "script.json"])
    worker.main(["run", "x", "--month-limit-usd", "1", "--script", "script.json"])
    assert "RELAY_EVIDENCE" not in capsys.readouterr().err
