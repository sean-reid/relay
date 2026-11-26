from pathlib import Path
from typing import Any

import pytest

from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_worker.main import main

BOT = "examplebot[bot] <12345+examplebot[bot]@users.noreply.github.com>"
REFUSED = "Someone <someone@gmail.com>"


def test_a_refused_flag_exits_before_any_work(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["run", "abc", "--month-limit-usd", "5", "--commit-as", REFUSED])
    assert stop.value.code == 2
    assert "relay <relay@localhost.invalid> or" in capsys.readouterr().err


def test_a_refused_environment_value_exits_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_COMMIT_AS", REFUSED)
    with pytest.raises(SystemExit) as stop:
        main(["run", "abc", "--month-limit-usd", "5"])
    assert stop.value.code == 2
    assert "relay <relay@localhost.invalid> or" in capsys.readouterr().err


def test_a_refused_environment_value_exits_even_with_a_valid_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_COMMIT_AS", REFUSED)
    with pytest.raises(SystemExit) as stop:
        main(["run", "abc", "--month-limit-usd", "5", "--commit-as", BOT])
    assert stop.value.code == 2
    assert "RELAY_COMMIT_AS" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "env", "expected"),
    [
        (["--commit-as", BOT], None, CommitIdentity.parse(BOT)),
        ([], BOT, CommitIdentity.parse(BOT)),
        ([], None, PLACEHOLDER),
    ],
)
def test_main_hands_the_identity_to_work_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
    env: str | None,
    expected: CommitIdentity,
) -> None:
    monkeypatch.delenv("RELAY_COMMIT_AS", raising=False)
    if env:
        monkeypatch.setenv("RELAY_COMMIT_AS", env)
    seen: dict[str, Any] = {}

    def stop(*args: Any, **kwargs: Any) -> None:
        seen.update(kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr("relay_worker.main.work_run", stop)
    monkeypatch.setattr("relay_worker.main.resolve", lambda records, reference: reference)
    store = ["--store", str(tmp_path)]
    assert main(["run", "abc", *store, "--month-limit-usd", "5", *argv]) == 130
    assert seen["identity"] == expected
