"""Made-up shop orders for the lab. Coolify deploys this app."""

import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

VERSION = 1


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self.reply(200, {"ok": True, "version": VERSION})
        elif path == "/orders":
            order_id = time.time_ns() // 1_000_000
            self.reply(200, [{"id": order_id, "customer_email": f"customer-{order_id}@example.com"}])
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        match = re.fullmatch(r"/orders/(\d+)/confirm", self.path)
        if match:
            self.reply(200, {"id": int(match[1]), "confirmed": True})
        else:
            self.reply(404, {"error": "not found"})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
