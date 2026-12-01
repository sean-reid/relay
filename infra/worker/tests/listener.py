"""A one-route HTTP listener for the notify test: records each POST body and answers with a chosen status."""

import http.server
import sys

port_file, body_file, status_file = sys.argv[1:4]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        with open(body_file, "ab") as handle:
            handle.write(body + b"\n--request--\n")
        with open(status_file) as handle:
            status = int(handle.read().strip() or "200")
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
with open(port_file, "w") as handle:
    handle.write(str(server.server_address[1]))
server.serve_forever()
