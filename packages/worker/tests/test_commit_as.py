import pytest

from relay_worker.main import main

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
