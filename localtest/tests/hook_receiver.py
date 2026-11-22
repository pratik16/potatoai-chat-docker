"""Tiny loopback HTTP sink for backup_drill.sh: records alert webhooks and healthcheck pings.

    python -I hook_receiver.py <port-file> <log-file>

Binds 127.0.0.1 on a free port, writes the port to <port-file>, appends one line per
request to <log-file> as "METHOD<TAB>PATH<TAB>BODY", and exits on GET /__quit.
Stdlib only, loopback only, never forwards anything.
"""
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT_FILE, LOG_FILE = sys.argv[1], sys.argv[2]


class Handler(BaseHTTPRequestHandler):
    def _record(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write("%s\t%s\t%s\n" % (self.command, self.path, body.replace("\n", " ")))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")
        if self.path == "/__quit":
            self.server.quit = True

    do_GET = do_POST = do_HEAD = _record

    def log_message(self, *args):
        pass


srv = HTTPServer(("127.0.0.1", 0), Handler)
srv.quit = False
with open(PORT_FILE, "w") as fh:
    fh.write(str(srv.server_address[1]))
srv.timeout = 1
for _ in range(1800):  # hard stop after ~30 minutes even if never told to quit
    srv.handle_request()
    if srv.quit:
        break
