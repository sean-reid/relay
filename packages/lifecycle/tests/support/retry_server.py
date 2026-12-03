"""A local HTTP server that treats its connections in order as a plan says."""

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager

BODY = b'{"Parameter": {"Name": "x", "Type": "String", "Value": "v"}}'
HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/x-amz-json-1.1\r\n"


class Server:
    """Each step of `plan` is for one connection: "drop" closes it, "hang" never answers it, and
    "answer" returns an SSM parameter."""

    def __init__(self, plan: list[str]) -> None:
        self.plan = plan
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.held: list[socket.socket] = []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        for step in self.plan:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            conn.recv(65536)
            if step == "answer":
                conn.sendall(HEAD + b"Content-Length: %d\r\n\r\n" % len(BODY) + BODY)
                conn.close()
            elif step == "drop":
                conn.close()
            else:
                self.held.append(conn)

    def close(self) -> None:
        self.sock.close()
        for conn in self.held:
            conn.close()


@contextmanager
def serving(plan: list[str]) -> Iterator[Server]:
    server = Server(plan)
    try:
        yield server
    finally:
        server.close()
