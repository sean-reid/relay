"""The programs the browser dependency steps run in a container, driven here with hand-built
archives and a local HTTPS server."""

import http.server
import io
import json
import ssl
import stat
import subprocess
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from relay_controller import deps_browsers_run as run

HOST = "127.0.0.1"


def archive(members: dict[str, bytes | zipfile.ZipInfo] | None = None, **modes: int) -> bytes:
    """A zip of `members`, name to bytes, with the unix mode of each name in `modes`."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in (members or {"chrome-linux64/chrome": b"#!/bin/sh\n"}).items():
            info = zipfile.ZipInfo(name)
            info.external_attr = modes.get(name, 0o644) << 16
            bundle.writestr(info, data if isinstance(data, bytes) else b"")
    return buffer.getvalue()


def unpacked(tmp_path: Path, data: bytes) -> Path:
    source = tmp_path / "in.zip"
    source.write_bytes(data)
    run.unpack(source, tmp_path / "out", "chromium 1")
    return tmp_path / "out"


def test_an_archive_is_unpacked_with_its_executable_bit(tmp_path: Path) -> None:
    out = unpacked(
        tmp_path,
        archive(
            {"chrome-linux64/chrome": b"x", "chrome-linux64/data.pak": b"y"},
            **{"chrome-linux64/chrome": 0o755},
        ),
    )
    assert stat.S_IMODE((out / "chrome-linux64/chrome").stat().st_mode) == 0o755
    assert stat.S_IMODE((out / "chrome-linux64/data.pak").stat().st_mode) == 0o644


@pytest.mark.parametrize("name", ["../escape", "a/../../escape", "/abs/file", "a\\b"])
def test_a_name_that_leaves_the_browser_or_is_not_plain_is_refused(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(run.RefusalError, match="path"):
        unpacked(tmp_path, archive({name: b"x"}))
    assert not (tmp_path / "escape").exists()


def test_a_symlink_member_is_refused(tmp_path: Path) -> None:
    with pytest.raises(run.RefusalError, match="holds the link"):
        unpacked(tmp_path, archive({"a/link": b"target"}, **{"a/link": stat.S_IFLNK | 0o777}))


def test_a_name_written_twice_is_refused(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("a/file", b"one")
        with pytest.warns(UserWarning, match="Duplicate name"):
            bundle.writestr("a/file", b"two")
    with pytest.raises(run.RefusalError, match="cannot be unpacked"):
        unpacked(tmp_path, buffer.getvalue())


def test_more_members_than_the_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "MAX_MEMBERS", 2)
    with pytest.raises(run.RefusalError, match="more than 2 files"):
        unpacked(tmp_path, archive({"a": b"1", "b": b"2", "c": b"3"}))


def test_more_unpacked_bytes_than_the_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "MAX_UNPACKED_BYTES", 10)
    with pytest.raises(run.RefusalError, match="unpacks to more than"):
        unpacked(tmp_path, archive({"a": b"x" * 11}))


def test_a_file_that_is_not_a_zip_is_refused(tmp_path: Path) -> None:
    with pytest.raises(run.RefusalError, match="cannot be unpacked"):
        unpacked(tmp_path, b"not a zip")


class Server:
    def __init__(self, port: int, cert: Path) -> None:
        self.port = port
        self.cert = cert
        self.answers: dict[str, Callable[[http.server.BaseHTTPRequestHandler], None]] = {}
        self.seen: list[str] = []

    def url(self, path: str) -> str:
        return f"https://{HOST}:{self.port}{path}"

    def body(self, path: str, data: bytes) -> None:
        def answer(handler: http.server.BaseHTTPRequestHandler) -> None:
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)

        self.answers[path] = answer

    def status(self, path: str, code: int, **headers: str) -> None:
        def answer(handler: http.server.BaseHTTPRequestHandler) -> None:
            handler.send_response(code)
            for name, value in headers.items():
                handler.send_header(name.replace("_", "-"), value)
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        self.answers[path] = answer


@contextmanager
def serving(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={HOST}",
            "-addext", f"subjectAltName=IP:{HOST}",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    found = Server(0, cert)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            found.seen.append(self.path)
            answer = found.answers.get(self.path)
            if answer is None:
                self.send_error(404)
            else:
                answer(self)

    server = http.server.ThreadingHTTPServer((HOST, 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    found.port = server.server_port
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield found
    finally:
        server.shutdown()
        server.server_close()


def entry(server: Server, path: str, **more: object) -> dict[str, object]:
    return {
        "name": "chromium",
        "revision": "1",
        "dir": "chromium-1",
        "url": server.url(path),
        "hosts": [HOST],
        "executable": "chrome-linux64/chrome",
    } | more


def test_a_redirect_to_a_listed_host_is_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        server.status("/first", 307, Location="/second")
        server.body("/second", b"payload")
        with run.open_at(server.url("/first"), [HOST], "chromium 1") as response:
            assert response.read() == b"payload"


def test_a_redirect_to_a_host_that_is_not_listed_or_to_http_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        server.status("/elsewhere", 307, Location="https://other.test/file.zip")
        server.status("/plain", 307, Location=f"http://{HOST}:{server.port}/file.zip")
        with pytest.raises(run.RefusalError, match=r"other\.test, which is not allowed"):
            run.open_at(server.url("/elsewhere"), [HOST], "chromium 1")
        with pytest.raises(run.RefusalError, match="not allowed"):
            run.open_at(server.url("/plain"), [HOST], "chromium 1")


def test_more_redirects_than_the_cap_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        server.status("/loop", 307, Location="/loop")
        with pytest.raises(run.RefusalError, match="redirected more than 3 times"):
            run.open_at(server.url("/loop"), [HOST], "chromium 1")
        assert len(server.seen) == run.MAX_REDIRECTS + 1


def test_a_missing_build_is_refused_and_a_busy_host_is_an_outage_with_its_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        server.status("/busy", 429, Retry_After="7")
        server.status("/long", 503, Retry_After="100000")
        with pytest.raises(run.RefusalError, match=r"not on the host \(404\)"):
            run.open_at(server.url("/none"), [HOST], "chromium 1")
        with pytest.raises(run.AwayError) as away:
            run.open_at(server.url("/busy"), [HOST], "chromium 1")
        assert away.value.wait == 7
        with pytest.raises(run.AwayError) as capped:
            run.open_at(server.url("/long"), [HOST], "chromium 1")
        assert capped.value.wait == run.MAX_WAIT_SECONDS


def fetching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *entries: dict[str, object]
) -> list[float]:
    """Point the program at a list and a download folder, and record its sleeps."""
    listed = tmp_path / "list.jsonl"
    listed.write_text("".join(json.dumps(item) + "\n" for item in entries))
    (tmp_path / "fetched").mkdir(exist_ok=True)
    slept: list[float] = []
    monkeypatch.setattr(run, "LIST", str(listed))
    monkeypatch.setattr(run, "ARCHIVES", str(tmp_path / "fetched"))
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


def test_a_whole_archive_is_downloaded_and_a_busy_host_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        data = archive()
        calls = {"n": 0}

        def flaky(handler: http.server.BaseHTTPRequestHandler) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                handler.send_response(429)
                handler.send_header("Retry-After", "5")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
            else:
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(data)))
                handler.end_headers()
                handler.wfile.write(data)

        server.answers["/a.zip"] = flaky
        slept = fetching(tmp_path, monkeypatch, entry(server, "/a.zip"))
        assert run.fetch() == 0
        assert slept == [5]
        assert (tmp_path / "fetched" / "chromium-1.zip").read_bytes() == data


def test_a_download_that_ends_early_is_retried_then_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        data = archive()
        server.body("/short.zip", data[: len(data) // 2])
        slept = fetching(tmp_path, monkeypatch, entry(server, "/short.zip"))
        assert run.fetch() == run.OUTAGE
        assert len(slept) == run.ATTEMPTS - 1
        assert not list((tmp_path / "fetched").iterdir())


def test_an_archive_over_the_size_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        server.body("/big.zip", archive({"a": b"x" * 5000}))
        fetching(tmp_path, monkeypatch, entry(server, "/big.zip"))
        monkeypatch.setattr(run, "MAX_ARCHIVE_BYTES", 100)
        assert run.fetch() == run.REFUSED


def test_a_build_the_host_does_not_have_is_a_refusal_and_a_busy_host_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        server.status("/busy.zip", 503)
        fetching(tmp_path, monkeypatch, entry(server, "/gone.zip"))
        assert run.fetch() == run.REFUSED
        fetching(tmp_path, monkeypatch, entry(server, "/busy.zip"))
        assert run.fetch() == run.OUTAGE


def test_install_unpacks_each_browser_and_marks_it_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetching(tmp_path, monkeypatch, entry(Server(1, tmp_path), "/x"))
    (tmp_path / "fetched" / "chromium-1.zip").write_bytes(
        archive({"chrome-linux64/chrome": b"x"}, **{"chrome-linux64/chrome": 0o755})
    )
    assert run.install(tmp_path / "mount") == 0
    assert (tmp_path / "mount" / "chromium-1" / run.MARKER).is_file()
    assert (tmp_path / "mount" / "chromium-1" / "chrome-linux64" / "chrome").is_file()


def test_install_fails_when_the_browser_has_no_runnable_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fetching(tmp_path, monkeypatch, entry(Server(1, tmp_path), "/x"))
    (tmp_path / "fetched" / "chromium-1.zip").write_bytes(archive({"chrome-linux64/other": b"x"}))
    assert run.install(tmp_path / "mount") == 1
    assert (
        "relay-install: chromium 1 has no runnable chrome-linux64/chrome" in capsys.readouterr().err
    )


def test_an_archive_put_there_before_the_fetch_is_not_downloaded_and_a_broken_one_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, monkeypatch) as server:
        good = archive()
        server.body("/a.zip", good)
        fetching(tmp_path, monkeypatch, entry(server, "/a.zip"))
        (tmp_path / "fetched" / "chromium-1.zip").write_bytes(archive({"kept": b"x"}))
        assert run.fetch() == 0
        assert server.seen == []
        (tmp_path / "fetched" / "chromium-1.zip").write_bytes(b"broken")
        assert run.fetch() == 0
        assert server.seen == ["/a.zip"]
        assert (tmp_path / "fetched" / "chromium-1.zip").read_bytes() == good
