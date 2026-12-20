"""Stands in for the pager, the ticket system and the heartbeat monitor: keeps every message it gets.

POST /<receiver> stores a message, GET / returns all of them. The first message to the pager is refused, as if the
pager service had a short outage, so a run also shows whether Alertmanager tries again.
"""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MESSAGES: list[dict[str, object]] = []


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        receiver = self.path.strip("/")
        first = not any(message["receiver"] == receiver for message in MESSAGES)
        status = 503 if receiver == "pager" and first else 200
        MESSAGES.append({"receiver": receiver, "time": time.time(), "answer": status, "alerts": body["alerts"]})
        self.answer(status, b"")

    def do_GET(self) -> None:
        self.answer(200, json.dumps(MESSAGES).encode())

    def answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("", 8080), Receiver).serve_forever()
