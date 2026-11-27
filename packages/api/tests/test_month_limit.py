import pytest

from relay_api.config import ConfigError, month_limit
from relay_api.handler import handler
from relay_api.main import main

LIMIT = "RELAY_MONTH_LIMIT_USD"


@pytest.mark.parametrize(
    ("raw", "shown"),
    [("250", "250.00"), ("250.5", "250.50"), ("0", "0.00"), ("12.345678901", "12.345678901")],
)
def test_a_set_limit_is_reported_as_a_canonical_decimal(raw: str, shown: str) -> None:
    assert month_limit({LIMIT: raw}) == shown


@pytest.mark.parametrize("environ", [{}, {LIMIT: ""}, {LIMIT: " "}])
def test_an_unset_limit_is_none(environ: dict[str, str]) -> None:
    assert month_limit(environ) is None


@pytest.mark.parametrize("raw", ["-1", "ten", "1e3", "NaN", "5 dollars", "$5", "1.0000000001"])
def test_an_invalid_limit_is_refused(raw: str) -> None:
    with pytest.raises(ConfigError, match=LIMIT):
        month_limit({LIMIT: raw})


def test_serving_refuses_to_start_with_an_invalid_limit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_AUTH_ISSUER", "http://127.0.0.1:1/pool")
    monkeypatch.setenv("RELAY_API_CLIENT_IDS", "cli")
    monkeypatch.setenv(LIMIT, "-5")
    assert main(["serve"]) == 2
    assert f"{LIMIT} must be a non-negative decimal" in capsys.readouterr().err


def test_the_function_refuses_an_invalid_limit_on_its_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(LIMIT, "lots")
    with pytest.raises(ConfigError):
        handler({}, None)
