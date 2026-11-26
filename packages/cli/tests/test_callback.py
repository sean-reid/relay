import socket
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from idp_fixture import FakeIdp
from test_login import login, printed_url, runner

from relay_cli.auth import MemoryStore
from relay_cli.callback import CallbackListener
from relay_cli.main import app


def request(port: int, target: str, method: str = "GET") -> tuple[int, dict[str, str], str]:
    url = f"http://127.0.0.1:{port}{target}"
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, method=method, data=b"x" if method == "POST" else None),
            timeout=5,
        ) as response:
            return response.status, dict(response.headers), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read().decode()


def closed(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except ConnectionRefusedError:
        return True
    return False


def test_the_listener_binds_loopback_on_a_free_port() -> None:
    with CallbackListener(0) as listener:
        assert listener.port > 0
        with socket.create_connection(("127.0.0.1", listener.port)) as client:
            assert client.getpeername()[0] == "127.0.0.1"
        assert listener._server is not None
        assert listener._server.server_address[0] == "127.0.0.1"


def test_only_the_first_callback_is_taken() -> None:
    with CallbackListener(0) as listener:
        assert request(listener.port, "/callback?state=s&code=first")[0] == 200
        assert request(listener.port, "/callback?state=s&code=second")[0] == 410
        assert listener.wait(1) == {"state": "s", "code": "first"}


@pytest.mark.parametrize("target", ["/", "/elsewhere", "/callback/", "/callbackx", "/Callback"])
def test_other_paths_are_refused_and_do_not_end_the_wait(target: str) -> None:
    with CallbackListener(0) as listener:
        assert request(listener.port, f"{target}?state=s&code=c")[0] == 404
        assert listener.wait(0.2) is None


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_other_methods_are_refused_and_do_not_end_the_wait(method: str) -> None:
    with CallbackListener(0) as listener:
        status, headers, _ = request(listener.port, "/callback?state=s&code=c", method)
        assert status == 405
        assert headers["Allow"] == "GET"
        assert listener.wait(0.2) is None


@pytest.mark.parametrize(
    "query", ["", "?code=c", "?state=a&state=b&code=c", "?state=s&code=a&code=b"]
)
def test_callbacks_without_one_state_or_with_repeats_are_refused(query: str) -> None:
    with CallbackListener(0) as listener:
        assert request(listener.port, f"/callback{query}")[0] == 400
        assert listener.wait(0.2) is None


def test_the_response_never_reflects_the_request() -> None:
    payload = quote('<script>alert(1)</script>"><img src=x onerror=y>')
    with CallbackListener(0) as listener:
        status, headers, page = request(
            listener.port, f"/callback?state={payload}&code={payload}&error_description={payload}"
        )
        assert status == 200
        assert "script" not in page
        assert "img" not in page
        assert "alert" not in page
        assert headers["Content-Security-Policy"] == "default-src 'none'"
        assert headers["X-Content-Type-Options"] == "nosniff"
        _, _, missing = request(listener.port, f"/{payload}")
        assert "script" not in missing
        assert "img" not in missing


def test_wait_returns_none_after_the_timeout() -> None:
    with CallbackListener(0) as listener:
        started = time.monotonic()
        assert listener.wait(0.2) is None
        assert time.monotonic() - started < 2


def test_the_port_is_released_when_the_block_exits() -> None:
    with CallbackListener(0) as listener:
        port = listener.port
    assert closed(port)


def test_the_port_is_released_when_the_block_raises() -> None:
    ports: list[int] = []

    def fail() -> None:
        with CallbackListener(0) as listener:
            ports.append(listener.port)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        fail()
    assert closed(ports[0])


@pytest.mark.parametrize("mode", ["ok", "wrong_state", "error", "no_code"])
def test_a_login_leaves_nothing_listening(idp: FakeIdp, mode: str) -> None:
    idp.authorize_mode = mode
    result = login(idp, MemoryStore())
    query = parse_qs(urlsplit(printed_url(result)).query)
    port = urlsplit(query["redirect_uri"][0]).port
    assert port
    assert closed(port)


def test_a_login_that_times_out_leaves_nothing_listening(idp: FakeIdp) -> None:
    args = ["login", "--auth-url", idp.url, "--issuer", idp.issuer, "--client-id", "c"]
    result = runner.invoke(app, [*args, "--port", "0", "--no-browser", "--timeout", "0.2"])
    assert result.exit_code == 1
    query = parse_qs(urlsplit(printed_url(result)).query)
    port = urlsplit(query["redirect_uri"][0]).port
    assert port
    assert closed(port)
