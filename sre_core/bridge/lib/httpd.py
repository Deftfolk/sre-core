"""The bridge's HTTP servers: /metrics (host loopback) plus HolmesGPT's read-only incident memory (/v1/incidents,
/v1/investigations; the observer's bearer token), and /holmes for the /sre slash command (pod network only). Both drop
a client after cfg.HTTP_HANDLER_TIMEOUT seconds."""

from __future__ import annotations

import hmac
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import common, history, slash, telemetry
from . import config as cfg


def history_token() -> str:
    """The observer's bearer token, mounted read-only into the bridge too ("" when absent: every request is refused)."""
    try:
        token = Path(cfg.HISTORY_TOKEN_FILE).read_text().strip()
    except OSError:
        return ""
    return token if len(token) >= 32 else ""


def serve_metrics(port: int | None = None, metrics: telemetry.Metrics | None = None) -> ThreadingHTTPServer:
    """GET /metrics on the pod (published on host loopback only). Counters, no alert text."""
    port = cfg.METRICS_PORT if port is None else port
    metrics = metrics or telemetry.METRICS

    history.RECORD_KEEP_DAYS = cfg.RECORD_KEEP_DAYS

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: str, ctype: str = "text/plain; charset=utf-8") -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/metrics":
                return self._send(200, metrics.render(), "text/plain; version=0.0.4")
            if url.path.startswith(("/v1/incidents", "/v1/investigations")):
                # HolmesGPT's incident memory: the observer's token, compared in constant time; no token, no data
                token = history_token()
                got = self.headers.get("Authorization") or ""
                if not token or not got.startswith("Bearer ") or not hmac.compare_digest(
                        got[len("Bearer "):].strip().encode(), token.encode()):
                    return self._send(401, "missing or wrong bearer token\n")
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query, max_num_fields=5).items() if v}
                return self._send(*history.answer(url.path, q, cfg.DATA_DIR))
            return self._send(404, "not found\n")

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
