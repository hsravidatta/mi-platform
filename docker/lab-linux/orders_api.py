"""Lab Orders API: a tiny HTTP service the S4 scenario breaks and AWX restarts.

GET /health -> 200 {"status": "ok", "host": ..., "started": ...}
GET /orders -> a few fake orders
Usage: python3 orders_api.py <bind address> <port>
"""
import datetime
import json
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BIND = sys.argv[1] if len(sys.argv) > 1 else "0.0.0.0"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8080
STARTED = datetime.datetime.now(datetime.timezone.utc).isoformat()


class H(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send(200, {"status": "ok", "host": socket.gethostname(), "bind": BIND, "started": STARTED})
        elif self.path.startswith("/orders"):
            self._send(200, {"orders": [{"id": 5000 + i, "status": "captured"} for i in range(3)]})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, *a):
        pass


ThreadingHTTPServer((BIND, PORT), H).serve_forever()
