"""The bridge's HTTP servers: /metrics (host loopback) and /holmes for the /sre slash command (pod
network only). Both drop a client after cfg.HTTP_HANDLER_TIMEOUT seconds."""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import common, slash, telemetry
from . import config as cfg


def serve_metrics(port: int | None = None, metrics: telemetry.Metrics | None = None) -> ThreadingHTTPServer:
    """GET /metrics on the pod (published on host loopback only). Counters, no alert text."""
    port = cfg.METRICS_PORT if port is None else port
    metrics = metrics or telemetry.METRICS

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            ok = self.path.split("?")[0] == "/metrics"
            data = (metrics.render() if ok else "not found\n").encode()
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt: str, *args) -> None:  # scraped every 30 s: stay quiet
            pass

    Handler.timeout = cfg.HTTP_HANDLER_TIMEOUT
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)  # noqa: S104 — pod netns; host port is loopback
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class _SlashHandler(BaseHTTPRequestHandler):
    """POST /holmes (the /sre slash command) only. There is no approval route: a write is approved by a reaction on
    the bridge's card, re-read from the chat server."""
    server_version = "ops-bridge"
    timeout = cfg.HTTP_HANDLER_TIMEOUT            # socket timeout per request: a slow client cannot pin a thread
    chat: slash.Chat

    def _send(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802 — http.server API
        route = urllib.parse.urlsplit(self.path).path
        if route != "/holmes":
            return self._send(404, {"text": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 16_384:
            return self._send(413, {"text": "bad request"})
        raw = self.rfile.read(length).decode("utf-8", "replace")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw, max_num_fields=40).items()}
        status, body = self.chat.handle(form, self.headers.get("Authorization") or "")
        common.log(f"/sre from {re.sub(r'[^A-Za-z0-9_.-]', '', form.get('user_name', ''))[:40] or '?'}: {status}")
        self._send(status, body)

    def do_GET(self) -> None:  # noqa: N802
        self._send(405, {"text": "POST only"})

    def log_message(self, fmt: str, *args: Any) -> None:  # never log query strings or bodies
        return


def start_slash_server(chat_path: Path, port: int | None = None) -> ThreadingHTTPServer:
    """Serve /holmes on the pod network (no hostPort: Mattermost reaches http://holmesgpt:<port>)."""
    handler = type("SlashHandler", (_SlashHandler,), {"chat": slash.Chat(chat_path)})
    srv = ThreadingHTTPServer(("0.0.0.0", cfg.SLASH_PORT if port is None else port), handler)  # noqa: S104
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="slash", daemon=True).start()
    common.log(f"/holmes endpoint listening on :{srv.server_address[1]}")
    return srv
