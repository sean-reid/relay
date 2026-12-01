"""A one-route HTTP listener for the notify test: records each POST body and answers like SNS with a chosen status."""

import http.server
import sys

port_file, body_file, status_file = sys.argv[1:4]
ACCEPTED = (
    b'<PublishResponse xmlns="http://sns.amazonaws.com/doc/2010-03-31/"><PublishResult>'
    b"<MessageId>m-1</MessageId></PublishResult><ResponseMetadata><RequestId>r-1</RequestId>"
    b"</ResponseMetadata></PublishResponse>"
)
REFUSED = (
    b'<ErrorResponse xmlns="http://sns.amazonaws.com/doc/2010-03-31/"><Error><Type>Sender</Type>'
    b"<Code>AuthorizationError</Code><Message>not allowed</Message></Error>"
    b"<RequestId>r-1</RequestId></ErrorResponse>"
)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        with open(body_file, "ab") as handle:
            handle.write(body + b"\n--request--\n")
        with open(status_file) as handle:
            status = int(handle.read().strip() or "200")
        reply = ACCEPTED if status == 200 else REFUSED
        self.send_response(status)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_args: object) -> None:
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
with open(port_file, "w") as handle:
    handle.write(str(server.server_address[1]))
server.serve_forever()
