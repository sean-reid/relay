"""A server on loopback that answers the one GitHub call the command makes, the way GitHub does:
GET /repos/OWNER/NAME/compare/main...SHA gives {"status": "identical"|"behind"|"ahead"|"diverged",
"behind_by": N}, or 404 for a commit the repository does not have, or another status when it is
told to. GET /repos/OWNER/NAME/releases/latest gives {"tag_name": ...}."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PATH = re.compile(r"^/repos/sean-reid/relay/compare/main\.\.\.([0-9a-f]+)(?:\?per_page=1)?$")
LATEST = "/repos/sean-reid/relay/releases/latest"


class GitHub:
    def __init__(self, default: str | int | None = "identical") -> None:
        self.default = default
        self.answers: dict[str, str | int | None] = {}
        self.behind: dict[str, int] = {}
        self.newest: str | int = "v0.15.0"
        self.asked: list[tuple[str, dict[str, str]]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                found = PATH.match(self.path)
                sha = found.group(1) if found else ""
                owner.asked.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                if self.path == LATEST:
                    self._send(owner.newest, tag=True)
                    return
                answer = owner.answers.get(sha, owner.default) if found else 404
                self._send(answer, behind=owner.behind.get(sha, 0))

            def _send(self, answer: str | int | None, behind: int = 0, tag: bool = False) -> None:
                if isinstance(answer, str):
                    code = 200
                    body = {"tag_name": answer} if tag else {"status": answer, "behind_by": behind}
                else:
                    code, body = answer or 404, {"message": "Not Found"}
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


_SHARED: list[GitHub] = []


def shared_github() -> GitHub:
    """One GitHub stand-in for the whole test run; it says every commit is on main."""
    if not _SHARED:
        _SHARED.append(GitHub())
    return _SHARED[0]
