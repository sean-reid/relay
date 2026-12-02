import logging
from typing import Any

import pytest

import relay_broker.broker  # noqa: F401
from relay_broker.sources import KeySource, KeyUnreadableError

KEY = "/relay/secrets/github-app-key"
IDENTIFIER = "/relay/secrets/github-app-id"
Ssm = Any


def test_the_key_and_id_are_read_decrypted_and_kept(ssm_server: Ssm, app_key: Any) -> None:
    source = KeySource(ssm_server.client(), KEY, IDENTIFIER)
    held = source.get()
    assert held.app_id == ssm_server.values[IDENTIFIER]
    assert held.pem.decode() == ssm_server.values[KEY]
    assert source.get() is held
    assert [(r["Name"], r["WithDecryption"]) for r in ssm_server.requests] == [
        (IDENTIFIER, True),
        (KEY, True),
    ]


def test_the_key_never_reaches_a_log_even_with_every_logger_at_debug(
    ssm_server: Ssm, caplog: pytest.LogCaptureFixture
) -> None:
    logging.getLogger().setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    KeySource(ssm_server.client(), KEY, IDENTIFIER).get()
    for line in ssm_server.values[KEY].splitlines():
        if line and "PRIVATE KEY" not in line:
            assert line not in caplog.text


def test_the_libraries_that_could_log_a_reply_are_held_at_warning() -> None:
    for name in ("boto3", "botocore", "urllib3", "httpx2", "httpcore", "httpcore2"):
        assert logging.getLogger(name).level == logging.WARNING


def test_neither_the_repr_nor_the_error_shows_the_key(ssm_server: Ssm) -> None:
    source = KeySource(ssm_server.client(), KEY, IDENTIFIER)
    body = ssm_server.values[KEY].splitlines()[1]
    source.get()
    assert body not in repr(source)
    assert body not in repr(source.get())
    ssm_server.failing.add(KEY)
    broken = KeySource(ssm_server.client(), KEY, IDENTIFIER)
    with pytest.raises(KeyUnreadableError) as raised:
        broken.get()
    assert str(raised.value) == "the App's key could not be read"
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


@pytest.mark.parametrize("blank", [KEY, IDENTIFIER])
def test_a_blank_parameter_is_unreadable(ssm_server: Ssm, blank: str) -> None:
    ssm_server.values[blank] = "  "
    with pytest.raises(KeyUnreadableError):
        KeySource(ssm_server.client(), KEY, IDENTIFIER).get()
