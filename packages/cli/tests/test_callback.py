import contextlib
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from idp_fixture import FakeIdp
from test_login import Browser, login, printed_url, runner

from relay_cli import callback
from relay_cli.auth import MemoryStore
from relay_cli.callback import CallbackListener
from relay_cli.main import app

STATE = "s"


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
    with CallbackListener(0, STATE) as listener:
        assert listener.port > 0
        with socket.create_connection(("127.0.0.1", listener.port)) as client:
            assert client.getpeername()[0] == "127.0.0.1"
        assert listener._server is not None
        assert listener._server.server_address[0] == "127.0.0.1"


def test_only_the_first_callback_is_taken() -> None:
    with CallbackListener(0, STATE) as listener:
        assert request(listener.port, "/callback?state=s&code=first")[0] == 200
        assert request(listener.port, "/callback?state=s&code=second")[0] == 410
        assert listener.wait(1) == {"state": "s", "code": "first"}


@pytest.mark.parametrize("target", ["/", "/elsewhere", "/callback/", "/callbackx", "/Callback"])
def test_other_paths_are_refused_and_do_not_end_the_wait(target: str) -> None:
    with CallbackListener(0, STATE) as listener:
        assert request(listener.port, f"{target}?state=s&code=c")[0] == 404
        assert listener.wait(0.2) is None


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_other_methods_are_refused_and_do_not_end_the_wait(method: str) -> None:
    with CallbackListener(0, STATE) as listener:
        status, headers, _ = request(listener.port, "/callback?state=s&code=c", method)
        assert status == 405
        assert headers["Allow"] == "GET"
        assert listener.wait(0.2) is None


@pytest.mark.parametrize(
    "query",
    ["", "?code=c", "?state=wrong&code=c", "?state=s&state=s&code=c", "?state=s&code=a&code=b"],
)
def test_callbacks_without_the_state_or_with_repeats_are_refused(query: str) -> None:
    with CallbackListener(0, STATE) as listener:
        assert request(listener.port, f"/callback{query}")[0] == 400
        assert listener.wait(0.2) is None


def test_the_response_never_reflects_the_request() -> None:
    payload = quote('<script>alert(1)</script>"><img src=x onerror=y>')
    with CallbackListener(0, STATE) as listener:
        status, headers, page = request(
            listener.port, f"/callback?state={STATE}&code={payload}&error_description={payload}"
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
    with CallbackListener(0, STATE) as listener:
        started = time.monotonic()
        assert listener.wait(0.2) is None
        assert time.monotonic() - started < 2


def test_the_port_is_released_when_the_block_exits() -> None:
    with CallbackListener(0, STATE) as listener:
        port = listener.port
    assert closed(port)


def test_the_port_is_released_when_the_block_raises() -> None:
    ports: list[int] = []

    def fail() -> None:
        with CallbackListener(0, STATE) as listener:
            ports.append(listener.port)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        fail()
    assert closed(ports[0])


@pytest.mark.parametrize("mode", ["ok", "error", "no_code"])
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


def test_a_wrong_state_is_refused_and_a_later_correct_request_is_taken() -> None:
    with CallbackListener(0, STATE) as listener:
        assert request(listener.port, "/callback?state=forged&code=evil")[0] == 400
        assert listener.wait(0.2) is None
        assert request(listener.port, "/callback?state=s&code=good")[0] == 200
        assert request(listener.port, "/callback?state=s&code=again")[0] == 410
        assert listener.wait(1) == {"state": "s", "code": "good"}


def test_a_login_ignores_a_forged_callback_and_waits_for_the_real_one(idp: FakeIdp) -> None:
    idp.authorize_mode = "wrong_state"
    store = MemoryStore()
    result = login(idp, store, "--timeout", "1", browser=Browser(refused=True))
    assert result.exit_code == 1
    assert "no sign-in arrived" in result.output
    assert idp.token_requests == []
    assert store.entries == {}


def raw(port: int, request_line: str, host: str | None = None) -> int:
    headers = "" if host is None else f"Host: {host}\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(f"{request_line}\r\n{headers}\r\n".encode())
        reply = b""
        while chunk := client.recv(4096):
            reply += chunk
    return int(reply.split()[1]) if reply.startswith(b"HTTP/") else 0


@pytest.mark.parametrize(
    "target",
    [
        "//x/callback?state=s&code=c",
        "//callback?state=s&code=c",
        "http://127.0.0.1:{port}/callback?state=s&code=c",
        "http://localhost:{port}/callback?state=s&code=c",
        "/callback;x?state=s&code=c",
        "/./callback?state=s&code=c",
    ],
)
def test_only_the_exact_origin_form_path_is_taken(target: str) -> None:
    with CallbackListener(0, STATE) as listener:
        line = f"GET {target.format(port=listener.port)} HTTP/1.1"
        status = raw(listener.port, line, f"127.0.0.1:{listener.port}")
        assert status == 404
        assert listener.wait(0.2) is None


@pytest.mark.parametrize(
    "host", [None, "evil.example", "evil.example:{port}", "localhost", "127.0.0.1:1", "localhost:1"]
)
def test_a_foreign_host_header_is_refused(host: str | None) -> None:
    with CallbackListener(0, STATE) as listener:
        shown = host.format(port=listener.port) if host else None
        assert raw(listener.port, "GET /callback?state=s&code=c HTTP/1.1", shown) == 400
        assert listener.wait(0.2) is None


@pytest.mark.parametrize("name", ["localhost", "127.0.0.1"])
def test_both_loopback_host_names_are_taken(name: str) -> None:
    with CallbackListener(0, STATE) as listener:
        host = f"{name}:{listener.port}"
        assert raw(listener.port, "GET /callback?state=s&code=c HTTP/1.1", host) == 200
        assert listener.wait(1) == {"state": "s", "code": "c"}


def test_a_tab_separated_request_line_is_a_400_and_the_wait_goes_on() -> None:
    with CallbackListener(0, STATE) as listener:
        host = f"127.0.0.1:{listener.port}"
        assert raw(listener.port, "GET\t/callback?state=s&code=c\tHTTP/1.1", host) == 400
        assert raw(listener.port, "GET\t/callback?state=s&code=c", host) in (0, 400)
        assert raw(listener.port, "GET /callback?state=s&code=c", host) in (0, 400)
        assert raw(listener.port, "GET\t/callback?state=s&code=c\tHTTP/1.1\tx", host) in (0, 400)
        assert listener.wait(0.2) is None
        assert request(listener.port, "/callback?state=s&code=ok")[0] == 200
        assert listener.wait(1) == {"state": "s", "code": "ok"}


def test_a_request_line_with_extra_parts_is_a_400() -> None:
    with CallbackListener(0, STATE) as listener:
        line = "GET /callback?state=s&code=c extra HTTP/1.1"
        assert raw(listener.port, line, f"127.0.0.1:{listener.port}") == 400
        line = "GET /callback?state=s&code=a\tb HTTP/1.1"
        assert raw(listener.port, line, f"127.0.0.1:{listener.port}") == 400
        assert listener.wait(0.2) is None


def stall(port: int, count: int) -> list[socket.socket]:
    held = []
    for _ in range(count):
        client = socket.create_connection(("127.0.0.1", port), timeout=5)
        client.sendall(b"G")
        held.append(client)
    return held


def closed_by_server(held: list[socket.socket]) -> None:
    for client in held:
        client.settimeout(30)
        with contextlib.suppress(ConnectionResetError):
            assert client.recv(1024) == b""


def test_a_client_that_sends_one_byte_and_stalls_does_not_block_the_redirect() -> None:
    with CallbackListener(0, STATE) as listener:
        held = stall(listener.port, 3)
        try:
            assert request(listener.port, "/callback?state=s&code=ok")[0] == 200
            assert listener.wait(1) == {"state": "s", "code": "ok"}
        finally:
            for client in held:
                client.close()


def served_once_a_slot_is_free(port: int, target: str) -> int:
    """The status of the first request the listener answers. A connection past the cap is
    reset, and a slot frees a moment after its stalled connection is closed."""
    deadline = time.monotonic() + 10
    while True:
        try:
            return request(port, target)[0]
        except (ConnectionError, urllib.error.URLError):
            if time.monotonic() > deadline:
                raise
            time.sleep(0.02)


def test_stalled_connections_are_closed_at_the_deadline_and_the_cap_frees_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(callback, "CONNECTION_SECONDS", 0.5)
    with CallbackListener(0, STATE) as listener:
        started = time.monotonic()
        held = stall(listener.port, callback.MAX_CONNECTIONS + 12)
        try:
            closed_by_server(held)
            assert time.monotonic() - started < 10 * callback.CONNECTION_SECONDS
            assert served_once_a_slot_is_free(listener.port, "/callback?state=s&code=ok") == 200
            assert listener.wait(1) == {"state": "s", "code": "ok"}
        finally:
            for client in held:
                client.close()


def test_the_listener_never_serves_more_than_the_cap_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(callback, "CONNECTION_SECONDS", 30)
    with CallbackListener(0, STATE) as listener:
        held = stall(listener.port, callback.MAX_CONNECTIONS)
        try:
            time.sleep(0.2)
            with pytest.raises((ConnectionError, urllib.error.URLError, OSError)):
                request(listener.port, "/callback?state=s&code=ok")
        finally:
            for client in held:
                client.close()


def test_a_client_that_trickles_bytes_is_cut_off_at_the_connection_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(callback, "CONNECTION_SECONDS", 0.5)
    with CallbackListener(0, STATE) as listener:
        client = socket.create_connection(("127.0.0.1", listener.port), timeout=5)
        started = time.monotonic()
        cut = False
        try:
            for _ in range(40):
                client.sendall(b"G")
                time.sleep(0.1)
        except OSError:
            cut = True
        finally:
            client.close()
        assert cut
        assert time.monotonic() - started < 3.5


def test_a_silent_client_is_closed_at_the_connection_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(callback, "CONNECTION_SECONDS", 0.5)
    with (
        CallbackListener(0, STATE) as listener,
        socket.create_connection(("127.0.0.1", listener.port), timeout=3) as client,
    ):
        client.sendall(b"G")
        assert client.recv(1024) == b""
