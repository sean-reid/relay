"""The fetch program against a local server that misbehaves: a short body is an outage that is
tried again, never a crate that does not match its checksum."""

import hashlib
import http.server
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from relay_controller import deps_crates
from relay_controller.deps_crates import OutageError, _download, fetch

BODY = bytes(range(256)) * 8
DIGEST = hashlib.sha256(BODY).hexdigest()


class Server:
    def __init__(self, behaviours: list[str]) -> None:
        self.behaviours = behaviours
        self.calls = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                how = outer.behaviours[min(outer.calls, len(outer.behaviours) - 1)]
                outer.calls += 1
                self.close_connection = True
                if how == "whole":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(BODY)))
                    self.end_headers()
                    self.wfile.write(BODY)
                elif how == "short":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(BODY)))
                    self.end_headers()
                    self.wfile.write(BODY[:700])
                elif how == "chunked early":
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"800\r\n" + BODY[:700])
                elif how == "chunked whole":
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"800\r\n" + BODY + b"\r\n0\r\n\r\n")
                elif how == "other bytes":
                    other = bytes(len(BODY))
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(other)))
                    self.end_headers()
                    self.wfile.write(other)
                self.wfile.flush()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/crates"


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Server]]:
    made: list[Server] = []

    def start(*behaviours: str) -> Server:
        found = Server(list(behaviours))
        made.append(found)
        monkeypatch.setenv("RELAY_CRATES_URL", found.url)
        return found

    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(deps_crates, "ATTEMPTS", 3)
    yield start
    for found in made:
        found.server.shutdown()
        found.server.server_close()


@pytest.mark.parametrize("how", ["short", "chunked early"])
def test_a_body_that_ends_early_is_an_outage_after_the_usual_retries(
    serve: Callable[..., Server], how: str, tmp_path: Path
) -> None:
    served = serve(how)
    with pytest.raises(OutageError, match=r"demo 1\.0\.0"):
        _download("demo", "1.0.0", DIGEST, str(tmp_path))
    assert served.calls == 3
    assert not (tmp_path / "demo-1.0.0.crate").exists()


@pytest.mark.parametrize("how", ["short", "chunked early"])
def test_a_body_that_ends_early_once_is_fetched_on_the_next_try(
    serve: Callable[..., Server], how: str, tmp_path: Path
) -> None:
    served = serve(how, "whole")
    _download("demo", "1.0.0", DIGEST, str(tmp_path))
    assert served.calls == 2
    assert (tmp_path / "demo-1.0.0.crate").read_bytes() == BODY


def test_a_chunked_body_that_arrives_whole_is_fetched(
    serve: Callable[..., Server], tmp_path: Path
) -> None:
    serve("chunked whole")
    _download("demo", "1.0.0", DIGEST, str(tmp_path))
    assert (tmp_path / "demo-1.0.0.crate").read_bytes() == BODY


def test_a_whole_body_with_the_wrong_bytes_is_still_a_crate_that_does_not_match(
    serve: Callable[..., Server], tmp_path: Path
) -> None:
    served = serve("other bytes")
    with pytest.raises(deps_crates.CrateError, match=r"does not match the checksum"):
        _download("demo", "1.0.0", DIGEST, str(tmp_path))
    assert served.calls == 1


@pytest.mark.parametrize(
    ("how", "status", "line"),
    [
        ("short", deps_crates.OUTAGE, "relay-fetch: demo 1.0.0"),
        ("chunked early", deps_crates.OUTAGE, "relay-fetch: demo 1.0.0"),
        ("other bytes", deps_crates.REFUSED, "relay-fetch: refused demo 1.0.0 does not match"),
        ("whole", 0, ""),
    ],
)
def test_the_program_exits_with_the_status_that_says_whose_fault_it_is(
    serve: Callable[..., Server],
    how: str,
    status: int,
    line: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    serve(how)
    listing = tmp_path / "crates.txt"
    listing.write_text(f"demo 1.0.0 sha256:{DIGEST}\n")
    out = tmp_path / "out"
    out.mkdir()
    assert fetch(str(listing), str(out)) == status
    assert capsys.readouterr().err.startswith(line)
