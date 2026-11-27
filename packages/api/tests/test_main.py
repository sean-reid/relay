from pathlib import Path

import pytest

from relay_api.main import main


def test_serving_needs_an_issuer_and_client_ids(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RELAY_AUTH_ISSUER", raising=False)
    monkeypatch.delenv("RELAY_API_CLIENT_IDS", raising=False)
    assert main(["serve"]) == 2
    assert "RELAY_AUTH_ISSUER and RELAY_API_CLIENT_IDS" in capsys.readouterr().err


def test_serving_refuses_a_plain_http_issuer_off_this_machine(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_AUTH_ISSUER", "http://issuer.example.com/pool")
    monkeypatch.setenv("RELAY_API_CLIENT_IDS", "cli")
    assert main(["serve"]) == 2
    assert "https URL" in capsys.readouterr().err


def test_serving_refuses_to_start_on_the_file_store(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("RELAY_AUTH_ISSUER", "http://127.0.0.1:1/pool")
    monkeypatch.setenv("RELAY_API_CLIENT_IDS", "cli")
    monkeypatch.setenv("RELAY_STORE", str(tmp_path / "store"))
    assert main(["serve"]) == 2
    assert "needs the S3 inputs store" in capsys.readouterr().err
