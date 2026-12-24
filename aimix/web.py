"""Local dashboard: a tiny JSON API plus one page."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .roles import ROLES

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")


def make_server(app, port, lan=False):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def _trusted(self):
            """Other websites open in the same browser must not be able to drive the mixer."""
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if host in ("localhost", "127.0.0.1"):
                return True
            return lan and host.replace(".", "").isdigit()  # by IP address only: defeats DNS rebinding

        def do_GET(self):
            if not self._trusted():
                return self._send(403, {"error": "forbidden"})
            if self.path == "/":
                with open(PAGE, "rb") as f:
                    return self._send(200, f.read(), "text/html")
            if self.path == "/api/status":
                return self._send(200, app.status())
            if self.path == "/api/roles":
                return self._send(200, [[k, r.label] for k, r in ROLES.items()])
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._trusted() or self.headers.get("X-AIMix") != "1":  # custom header = same-origin only
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n < 10000 else None
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, {"error": "bad request"})
            try:
                result = app.command(self.path, body)
            except Exception as e:  # tell the operator instead of a silent dead button
                return self._send(500, {"error": "Something went wrong: %r" % e})
            self._send(200 if result is not None else 404, result or {"error": "not found"})

    return ThreadingHTTPServer(("0.0.0.0" if lan else "127.0.0.1", port), Handler)
