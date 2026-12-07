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


def test_a_replaced_pair_is_read_again_after_github_refuses_the_old_one(
    ssm_server: Ssm, github: Any
) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fake_github import private_pem

    from relay_broker.broker import Broker
    from relay_broker.sources import RepositoryList

    client = ssm_server.client()
    broker = Broker(
        None,  # type: ignore[arg-type]
        None,
        "bucket",
        KeySource(client, KEY, IDENTIFIER),
        RepositoryList(client, "/relay/config/broker_repositories"),
        github.url,
        github.clock.wall,
    )
    assert "token" in broker._issue("run-a", "OWNER/REPO")
    replacement = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    github.key = replacement
    assert broker._issue("run-a", "OWNER/REPO") == {"refused": "mint_failed"}
    ssm_server.values[KEY] = private_pem(replacement).decode()
    assert "token" in broker._issue("run-a", "OWNER/REPO")


def test_a_refused_key_that_is_unchanged_in_ssm_is_not_replaced(ssm_server: Ssm) -> None:
    source = KeySource(ssm_server.client(), KEY, IDENTIFIER)
    source.get()
    assert source.refresh() is False
    ssm_server.failing.add(KEY)
    assert source.refresh() is False
    assert source.get().pem.decode() == ssm_server.values[KEY]


def _broker(ssm_server: Ssm, github: Any) -> Any:
    from relay_broker.broker import Broker
    from relay_broker.sources import RepositoryList

    client = ssm_server.client()
    return Broker(
        None,  # type: ignore[arg-type]
        None,
        "bucket",
        KeySource(client, KEY, IDENTIFIER),
        RepositoryList(client, "/relay/config/broker_repositories"),
        github.url,
        github.clock.wall,
    )


def test_only_a_401_reads_the_pair_again(ssm_server: Ssm, github: Any) -> None:
    from fake_github import Reply

    broker = _broker(ssm_server, github)
    github.script(Reply(503, "unavailable"))
    assert broker._issue("run-a", "OWNER/REPO") == {"refused": "mint_failed"}
    github.installed.discard("OWNER/REPO")
    assert broker._issue("run-a", "OWNER/REPO") == {"refused": "mint_failed"}
    github.installed.add("OWNER/REPO")
    github.script(Reply(429, "limited"))
    assert broker._issue("run-a", "OWNER/REPO") == {"refused": "mint_failed"}
    assert ssm_server.reads_of(KEY) == 1
    assert ssm_server.reads_of(IDENTIFIER) == 1


def test_a_401_reads_the_pair_once_more_and_no_further(ssm_server: Ssm, github: Any) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    broker = _broker(ssm_server, github)
    assert "token" in broker._issue("run-a", "OWNER/REPO")
    github.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for _ in range(3):
        assert broker._issue("run-a", "OWNER/REPO") == {"refused": "mint_failed"}
    assert ssm_server.reads_of(KEY) == 4
