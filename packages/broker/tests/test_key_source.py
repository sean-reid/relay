import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import boto3
import pytest
from botocore.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from fake_github import private_pem

import relay_broker.broker  # noqa: F401
from relay_broker.sources import KeySource, KeyUnreadableError

KEY = "/relay/secrets/github-app-key"
IDENTIFIER = "/relay/secrets/github-app-id"


class Ssm:
    """A local server that answers GetParameter in SSM's wire format."""

    def __init__(self, values: dict[str, str], fail: bool = False) -> None:
        self.values = values
        self.fail = fail
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                payload: dict[str, Any]
                if outer.fail:
                    status, payload = 400, {"__type": "AccessDeniedException", "Message": "no"}
                else:
                    status = 200
                    payload = {
                        "Parameter": {
                            "Name": body["Name"],
                            "Type": "SecureString",
                            "Value": outer.values[body["Name"]],
                            "Version": 1,
                        }
                    }
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/x-amz-json-1.1")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def client(self) -> Any:
        return boto3.session.Session().client(
            "ssm",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
            endpoint_url=f"http://127.0.0.1:{self.server.server_address[1]}",
            config=Config(retries={"total_max_attempts": 1}),
        )


@pytest.fixture
def pem() -> bytes:
    return private_pem(rsa.generate_private_key(public_exponent=65537, key_size=2048))


@pytest.fixture
def ssm(pem: bytes) -> Iterator[Ssm]:
    server = Ssm({KEY: pem.decode(), IDENTIFIER: "424242"})
    server.thread.start()
    yield server
    server.server.shutdown()
    server.server.server_close()


def test_the_key_and_id_are_read_decrypted_and_kept(ssm: Ssm, pem: bytes) -> None:
    source = KeySource(ssm.client(), KEY, IDENTIFIER)
    held = source.get()
    assert (held.app_id, held.pem) == ("424242", pem)
    assert source.get() is held
    assert [(r["Name"], r["WithDecryption"]) for r in ssm.requests] == [
        (IDENTIFIER, True),
        (KEY, True),
    ]


def test_the_key_never_reaches_a_log_even_with_every_logger_at_debug(
    ssm: Ssm, pem: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    logging.getLogger().setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    KeySource(ssm.client(), KEY, IDENTIFIER).get()
    for line in pem.decode().splitlines():
        if line and "PRIVATE KEY" not in line:
            assert line not in caplog.text


def test_the_libraries_that_could_log_a_reply_are_held_at_warning() -> None:
    for name in ("boto3", "botocore", "urllib3", "httpx2", "httpcore", "httpcore2"):
        assert logging.getLogger(name).level == logging.WARNING


def test_neither_the_repr_nor_the_error_shows_the_key(ssm: Ssm, pem: bytes) -> None:
    source = KeySource(ssm.client(), KEY, IDENTIFIER)
    source.get()
    assert pem.decode().splitlines()[1] not in repr(source)
    assert pem.decode().splitlines()[1] not in repr(source.get())
    ssm.fail = True
    broken = KeySource(ssm.client(), KEY, IDENTIFIER)
    with pytest.raises(KeyUnreadableError) as raised:
        broken.get()
    assert str(raised.value) == "the App's key could not be read"
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


@pytest.mark.parametrize("missing", [KEY, IDENTIFIER])
def test_a_blank_parameter_is_unreadable(pem: bytes, missing: str) -> None:
    values = {KEY: pem.decode(), IDENTIFIER: "424242"} | {missing: "  "}
    server = Ssm(values)
    server.thread.start()
    try:
        with pytest.raises(KeyUnreadableError):
            KeySource(server.client(), KEY, IDENTIFIER).get()
    finally:
        server.server.shutdown()
        server.server.server_close()
