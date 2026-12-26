"""Authenticated loopback transport. Only the trusted HTML bootstrap sees the token."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

from .control import Conflict, SynapseControlService

_UI = Path(__file__).resolve().parent / "ui_dist"
_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; frame-ancestors 'none'")
_LIMIT = 262144


class _Server(ThreadingHTTPServer):
    def server_close(self):
        self.stopping.set()
        super().server_close()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_bytes(self, status, data, mime, *, html=False):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if html:
            self.send_header("Content-Security-Policy", _CSP)
        self.end_headers()
        self.wfile.write(data)

    def reply(self, status, data):
        self.send_bytes(status, json.dumps(data).encode(), "application/json; charset=utf-8")

    def error(self, code, message):
        self.reply(code, {"error": message})

    def do_GET(self):
        try:
            self.route()
        except (ConnectionError, TimeoutError):
            return
        except Conflict as exc:
            self.error(409, str(exc))
        except KeyError as exc:
            self.error(404, str(exc))
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            self.error(400, str(exc))
        except Exception:
            self.error(500, "Internal server error")

    do_POST = do_GET

    def route(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or len(self.headers.get_all("Host")) != 1:
            return self.error(403, "Invalid Host")
        url = urlsplit(self.path)
        path = unquote(url.path, errors="strict")
        if url.netloc or url.scheme or "\\" in path or "\0" in path or ".." in path.split("/"):
            return self.error(403, "Invalid path")
        if not path.startswith("/api/"):
            if self.command == "GET":
                return self.static(path)
            return self.error(404, "Unknown endpoint")
        expected = ("Bearer " + self.server.auth_token).encode()
        if (not secrets.compare_digest(self.headers.get("Authorization", "").encode(), expected)
                or len(self.headers.get_all("Authorization")) != 1):
            return self.error(401, "Bearer token required")
        if self.command == "POST":
            origins = self.headers.get_all("Origin", [])
            if ((origins and origins != ["http://" + host])
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                return self.error(403, "Same origin required")
            return self.post(path)
        c = self.server.control
        if path == "/api/state":
            data = c.get_state()
        elif path == "/api/roster":
            data = c.get_roster()
        elif path == "/api/events":
            return self.events()
        elif path.startswith("/api/missions/"):
            data = c.get_mission_detail(path.removeprefix("/api/missions/"))
        elif path.startswith("/api/artifacts/"):
            data = c.get_artifact(path.removeprefix("/api/artifacts/"))
            if not data:
                raise KeyError("Unknown artifact")
        elif path == "/api/diff":
            query = parse_qs(url.query)
            data = c.get_candidate_diff(query.get("mission_id", [None])[0], query.get("candidate_id", [None])[0])
        else:
            raise KeyError("Unknown endpoint")
        self.reply(200, data)

    def static(self, path):
        if path == "/":
            index = _UI / "index.html"
            html = (index.read_text("utf-8") if index.is_file() else
                    "<!doctype html><html><head><title>Synapse Mission Control</title></head>"
                    "<body>Synapse Mission Control API is running.</body></html>")
            bootstrap = json.dumps(dict(token=self.server.auth_token, apiBase=""), separators=(",", ":"))
            script = f"<script>window.__SYNAPSE_BOOTSTRAP__ = {bootstrap};</script>"
            html = html.replace("<head>", "<head>" + script, 1) if "<head>" in html else script + html
            return self.send_bytes(200, html.encode(), "text/html; charset=utf-8", html=True)
        if path.startswith("/assets/") and ":" not in path:
            root = _UI / "assets"
            target = (root / path[len("/assets/"):]).resolve()
            if target.is_relative_to(root) and target.is_file():
                mime = "text/javascript" if target.suffix == ".js" else mimetypes.guess_type(target.name)[0]
                return self.send_bytes(200, target.read_bytes(), mime or "application/octet-stream")
        raise KeyError("Unknown asset")

    def post(self, path):
        if "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) != 1:
            raise ValueError("A single Content-Length is required")
        size = int(self.headers["Content-Length"])
        if size > _LIMIT:
            self.connection.settimeout(2)
            remaining = min(size, _LIMIT * 4)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            self.close_connection = True
            return self.error(413, "Request too large")
        if size < 0 or self.headers.get_content_type() != "application/json":
            raise ValueError("Expected application/json")
        self.connection.settimeout(10)
        body = json.loads(self.rfile.read(size).decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object")
        key = self.headers.get("Idempotency-Key")
        if key is None:
            return self.reply(*self.mutate(path, body))
        if not key.strip() or len(key) > 256:
            raise ValueError("Invalid idempotency key")
        fingerprint = hashlib.sha256(json.dumps([path, body], sort_keys=True).encode()).digest()
        cache = self.server.replays
        with self.server.replay_lock:
            if key in cache:
                saved, data = cache[key]
                if saved != fingerprint:
                    raise Conflict("Idempotency key reused for a different request")
                status = 200
            else:
                status, data = self.mutate(path, body)
                cache[key] = (fingerprint, data)
                if len(cache) > 256:
                    cache.popitem(last=False)
        self.reply(status, data)

    def mutate(self, path, body):
        c = self.server.control
        if path == "/api/bindings":
            result = c.update_bindings(body)
        elif path in ("/api/run", "/api/demo"):
            if "verify_cmd" in body or "demo" in body:
                raise ValueError("Use verification_profile and verification_targets")
            run = c.run_demo_mission if path == "/api/demo" else c.dispatch_mission
            return 202, run(**body)
        elif path == "/api/cancel":
            result = c.cancel_mission(**body)
            return (202 if result["state"] == "cancelling" else 200), result
        elif path == "/api/override":
            result = c.override_mission(body.get("mission_id"), body)
        elif path == "/api/steer":
            result = c.steer_mission(**body)
        else:
            raise KeyError("Unknown endpoint")
        return 200, result

    def events(self):
        c = self.server.control
        # The durable Cortex seq is the only replay cursor. Snapshot refreshes
        # (including live role telemetry) never advance that cursor.
        last = self.headers.get("Last-Event-ID")
        cursor = int(last) if last is not None else c.cortex.head_seq()
        if not 0 <= cursor < 2**63:
            raise ValueError("Invalid Last-Event-ID")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.connection.settimeout(15)
        heartbeat, previous = time.monotonic(), None
        if last is None:
            with c.cortex.db() as db:
                previous = (db.execute("SELECT revision FROM projection").fetchone()[0], c.get_roster()["saved"])
            snapshot = c.get_state()
            cursor = snapshot["head_seq"]
            self.wfile.write(f"id: {cursor}\nevent: snapshot\ndata: {json.dumps(snapshot)}\n\n".encode())
        while not self.server.stopping.is_set():
            # SQLite is the backlog. A blocked client holds at most 64 events
            # in memory and never holds a read transaction during socket I/O.
            with c.cortex.db() as db:
                rows = db.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT 64", (cursor,)).fetchall()
                revision = db.execute("SELECT revision FROM projection").fetchone()[0]
            for row in rows:
                cursor = row["seq"]
                data = json.dumps(dict(row))
                self.wfile.write(f"id: {cursor}\nevent: {row['event_type']}\ndata: {data}\n\n".encode())
            if len(rows) == 64:
                continue
            roster = c.get_roster()["saved"]
            if previous != (revision, roster):
                previous = revision, roster
                self.wfile.write(f"event: snapshot\ndata: {json.dumps(c.get_state())}\n\n".encode())
            if time.monotonic() - heartbeat >= 15:
                self.wfile.write(b": heartbeat\n\n")
                heartbeat = time.monotonic()
            self.wfile.flush()
            self.server.stopping.wait(0.2)


def make_api_server(workdir, host="127.0.0.1", port=18890, *, control=None) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Loopback only")
    control = control if control is not None else SynapseControlService(workdir)
    server = _Server(("127.0.0.1", port), _Handler)
    server.auth_token = secrets.token_urlsafe(32)
    server.control = control
    server.replays = OrderedDict()
    server.replay_lock = threading.Lock()
    server.stopping = threading.Event()
    return server


def serve_api(workdir, port=18890, *, open_browser=False):
    with make_api_server(workdir, port=port) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Synapse Mission Control {url}", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
