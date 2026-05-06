"""HTTP wrapper around get_metrics — stdlib only, no framework."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

from api import get_metrics


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/metrics":
            self._send_json(404, {"error": "not found"})
            return

        qs = parse_qs(urlparse(self.path).query)
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON body"})
            return

        events = body.get("events")
        if not isinstance(events, list):
            self._send_json(400, {"error": "body.events must be a list"})
            return

        try:
            result = get_metrics(
                events,
                country=qs.get("country", [None])[0],
                from_date=qs.get("from_date", [None])[0],
                to_date=qs.get("to_date", [None])[0],
            )
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        self._send_json(200, result)

    def log_message(self, format: str, *args) -> None:
        pass


def main(host: str = "0.0.0.0", port: int = 8000) -> None:
    server = HTTPServer((host, port), Handler)
    print(f"Listening on http://{host}:{port}/metrics")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
