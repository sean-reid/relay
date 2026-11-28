import base64
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from relay_publish.publish import push_environment

TOKEN = "ghs_installation_token_for_tests"
EXPECTED = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()


class Recorder:
    """A plain HTTP server that records the Authorization header of every request."""

    def __init__(self) -> None:
        self.authorizations: list[str | None] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                recorder.authorizations.append(self.headers.get("Authorization"))
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def recorder() -> Iterator[Recorder]:
    server = Recorder()
    yield server
    server.stop()


def _ls_remote(env: dict[str, str], url: str, where: Path) -> None:
    subprocess.run(
        ["git", "ls-remote", "--", url],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=where,
    )


def test_the_header_is_sent_to_the_scope_it_names(recorder: Recorder, tmp_path: Path) -> None:
    env = push_environment(TOKEN, tmp_path, scope=recorder.url)
    _ls_remote(env, f"{recorder.url}repo.git", tmp_path)
    assert recorder.authorizations
    assert set(recorder.authorizations) == {EXPECTED}


def test_the_header_for_github_is_withheld_from_any_other_host(
    recorder: Recorder, tmp_path: Path
) -> None:
    env = push_environment(TOKEN, tmp_path)
    assert env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
    _ls_remote(env, f"{recorder.url}repo.git", tmp_path)
    assert recorder.authorizations
    assert set(recorder.authorizations) == {None}
