#!/usr/bin/env python3
"""The observer: a read-only HTTP view of a product's Podman host for the SRE agent.

Runs on the host (a launchd job, <label prefix>ops-observer) so no container ever mounts the podman
socket. Binds 127.0.0.1:<pack integrations.observer.port>; containers reach it through the host gateway.

  GET /healthz                          no auth
  GET /metrics                          no auth: Prometheus text (container running / restarts /
                                        exit code / memory, launchd <label prefix>* job health);
                                        values only, the same data Prometheus re-serves unauthenticated
                                        on its own loopback port, so a token here would protect nothing
  GET /v1/ps                            this stack's containers (state, restarts, exit code)
  GET /v1/stats                         one-shot resource usage
  GET /v1/inspect/<container>           env values and secret mounts redacted
  GET /v1/logs/<container>?tail=N[&since=30m]   N <= 300, since <= 24h, secrets redacted
  GET /v1/deploy/history                last 40 lines of the deploy history
  GET /v1/deploy/test-report            the latest post-deploy test report
  GET /v1/sandboxes                     OpenShell agent sandboxes: phase, restarts, last termination
  GET /v1/sandbox-logs/<name>?tail=N[&since=30m]  a sandbox's log lines, secrets redacted
  GET /v1/sandbox-denials/<name>[?since=30m]      only the policy decisions that DENIED something

Every /v1 request needs `Authorization: Bearer <token>` (token file written 0600 at install
from the product's secrets). Any other method is 405. Logs carry method, path and status only.
"""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config
from . import kube
from . import metrics as observer_metrics
from . import openshell as openshell_ro
from . import platform as platform_ro
from . import podman as podman_ro
from . import signals as signals_ro

FIXTURE_NAME = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")   # alert names are CamelCase
HISTORY_LINES = 40


def authorized(header: str | None, token: str) -> bool:
    if not token or not header or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[len("Bearer "):].strip().encode(), token.encode())


_DATE = __import__("re").compile(r"^\d{4}-\d{2}-\d{2}$")
_HHMMSS = __import__("re").compile(r"^\d{2}:\d{2}:\d{2}$")
_KIND = __import__("re").compile(r"^[a-z]{1,20}$")


def _frozen_history(hf: Path, parts: list[str], query: dict[str, str]) -> tuple[int, str]:
    """The case's frozen incident memory, answered by the bridge's own code (bridge.lib.history) as in production."""
    import tempfile
    from ..bridge.lib import history
    frozen = json.loads(hf.read_text())
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        (data / "history").mkdir()
        (data / "history" / "state.json").write_text(json.dumps({"alerts": frozen.get("state") or {}}))
        for i, rec in enumerate(frozen.get("investigations") or []):
            at = str(rec.get("at") or "1970-01-01T00:00:00+00:00")
            kind = str(rec.get("kind") or "incident")
            # names come from the case file: a date, a time and a word only, so nothing lands outside the temp dir
            if not (_DATE.match(at[:10]) and _HHMMSS.match(at[11:19]) and _KIND.match(kind)):
                return 400, f"frozen history: bad investigation record {i} (at {at[:25]!r}, kind {kind[:20]!r})\n"
            day = data / "investigations" / at[:10]
            day.mkdir(parents=True, exist_ok=True)
            (day / f"{at[11:19].replace(':', '')}-{i:03d}-{kind}.json").write_text(json.dumps(rec))
        return history.answer("/" + "/".join(parts), query, data)


def fixture(parts: list[str], query: dict[str, str] | None = None) -> tuple[int, str] | None:
    """Fixtures mode (evals): /v1/<a>/<b> is served from <fixtures>/<a>__<b>.txt; never the live host."""
    if config.FIXTURES is None:
        return None
    hf = config.FIXTURES / "history.json"
    if parts[1:2] in (["incidents"], ["investigations"]) and hf.is_file():
        return _frozen_history(hf, parts, query)
    name = "__".join(parts[1:])
    f = config.FIXTURES / f"{name}.txt"
    if not FIXTURE_NAME.match(name) or not f.is_file():
        return 404, f"ops-observer (fixtures): no fixture for /{'/'.join(parts)}\n"
    return 200, podman_ro.redact(f.read_text())


def _view():
    """Podman on a host. Kubernetes when the pack names the namespaces it owns."""
    if config.NAMESPACES:
        from . import kube
        return kube
    return podman_ro


def route(path: str, query: dict[str, list[str]]) -> tuple[int, str]:
    """Pure dispatch: (status, body). Raises nothing; podman_ro.UsageError becomes 400."""
    q = {k: v[0] for k, v in query.items() if v}
    parts = [p for p in path.split("/") if p]
    canned = fixture(parts, q) if parts[:1] == ["v1"] else None
    if canned is not None:
        return canned
    try:
        view = _view()
        if parts == ["v1", "ps"]:
            return 200, view.cmd_ps()
        if parts == ["v1", "stats"]:
            return 200, view.cmd_stats()
        if parts == ["v1", "events"] and config.NAMESPACES:
            return 200, kube.cmd_events()
        if len(parts) == 3 and parts[:2] == ["v1", "inspect"]:
            return 200, view.cmd_inspect(parts[2])
        if len(parts) == 3 and parts[:2] == ["v1", "logs"]:
            return 200, view.cmd_logs(parts[2], q.get("tail", "100"), q.get("since") or None)
        if parts == ["v1", "platform"] and config.PLATFORM:
            return 200, platform_ro.cmd_platform()
        if parts == ["v1", "sandboxes"]:
            return 200, (platform_ro.cmd_sandboxes() if config.PLATFORM else openshell_ro.cmd_sandboxes())
        if len(parts) == 3 and parts[:2] == ["v1", "sandbox-logs"]:
            view_logs = platform_ro.cmd_logs if config.PLATFORM else openshell_ro.cmd_logs
            return 200, view_logs(parts[2], q.get("tail", "100"), q.get("since") or None)
        if len(parts) == 3 and parts[:2] == ["v1", "sandbox-denials"]:
            view_denials = platform_ro.cmd_denials if config.PLATFORM else openshell_ro.cmd_denials
            return 200, view_denials(parts[2], q.get("since") or None)
        if parts == ["v1", "prometheus", "query"]:
            return 200, signals_ro.prometheus_query(q.get("query", ""))
        if parts == ["v1", "alertmanager", "alerts"]:
            return 200, signals_ro.alertmanager_alerts()
        if parts == ["v1", "alertmanager", "silences"]:
            return 200, signals_ro.alertmanager_silences()
        if len(parts) == 2 and parts[0] == "v1" and parts[1] in config.COLLECTORS:
            import json as _json
            data = config.COLLECTORS[parts[1]]()
            text = data if isinstance(data, str) else _json.dumps(data, indent=1, sort_keys=True, default=str)
            return 200, podman_ro.redact(text)
        if parts == ["v1", "deploy", "history"]:
            hist = config.DEPLOY_HISTORY
            lines = hist.read_text().splitlines()[-HISTORY_LINES:] if hist and hist.exists() else ["no deploy history"]
            return 200, "\n".join(lines) + "\n"
        if parts == ["v1", "deploy", "test-report"]:
            rep = config.TEST_REPORT
            return 200, podman_ro.redact(rep.read_text()) if rep and rep.exists() else "no test report\n"
    except podman_ro.UsageError as exc:
        return 400, f"ops-observer: {exc}\n"
    except Exception as exc:  # noqa: BLE001 — never a traceback to the client
        return 500, f"ops-observer: internal error ({type(exc).__name__})\n"
    return 404, "ops-observer: unknown path (see /v1/ps, /v1/logs/<container>?tail=N)\n"


class Handler(BaseHTTPRequestHandler):
    server_version = "ops-observer"
    token = ""

    def _send(self, code: int, body: str, ctype: str = "text/plain; charset=utf-8") -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/healthz":
            return self._send(200, "ok\n")
        if config.FIXTURES is not None and url.path in ("/api/v2/alerts", "/api/v2/silences", "/-/healthy"):
            # evals: the observer also plays Alertmanager's read-only API (the case's alert), never the live one
            name = {"/api/v2/alerts": "alerts", "/api/v2/silences": "silences", "/-/healthy": "healthy"}[url.path]
            f = config.FIXTURES / f"{name}.txt"
            return self._send(200, f.read_text() if f.is_file() else ("[]" if name != "healthy" else "ok\n"),
                              "application/json" if name != "healthy" else "text/plain; charset=utf-8")
        if config.FIXTURES is not None and url.path.startswith("/api/v1/"):
            return self._prometheus(url.path, {k: v[0] for k, v in parse_qs(url.query).items() if v})
        if url.path == "/metrics":
            try:
                return self._send(200, observer_metrics.cached_render(), "text/plain; version=0.0.4")
            except Exception as exc:  # noqa: BLE001 — never a traceback to the client
                return self._send(500, f"ops-observer: metrics failed ({type(exc).__name__})\n")
        # fixtures mode serves only the case's canned files and never the host: a product toolset (which holds no
        # observer token in the eval) reads its routes too
        if config.FIXTURES is None and not authorized(self.headers.get("Authorization"), self.token):
            return self._send(401, "ops-observer: missing or wrong bearer token\n")
        code, body = route(url.path, parse_qs(url.query))
        return self._send(code, body)

    def _prometheus(self, path: str, q: dict[str, str]) -> None:
        """Fixtures mode: Prometheus's HTTP API for the active case (sre_core.eval_prometheus)."""
        from .. import eval_prometheus as ep
        af = config.FIXTURES / "alerts.txt"
        try:
            alerts = json.loads(af.read_text()) if af.is_file() else []
            body = ep.answer(config.FIXTURES, path, q, time.time(), alerts,
                             lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=120))
        except Exception as exc:  # noqa: BLE001 — never a traceback to the client
            body = {"status": "error", "errorType": "internal", "error": f"eval Prometheus: {type(exc).__name__}"}
        return self._send(200 if body.get("status") == "success" else 400, json.dumps(body), "application/json")

    def do_POST(self) -> None:  # noqa: N802 — only the eval's Prometheus queries (fixtures mode)
        from .. import eval_prometheus as ep
        url = urlparse(self.path)
        if config.FIXTURES is None or not ep.POSTABLE.match(url.path):
            return self._refuse()
        n = min(int(self.headers.get("Content-Length") or 0), 65_536)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items() if v}
        return self._prometheus(url.path, {**{k: v[0] for k, v in parse_qs(url.query).items() if v}, **form})

    def _refuse(self) -> None:
        self._send(405, "ops-observer: read-only (GET only)\n")

    do_PUT = do_DELETE = do_PATCH = do_HEAD = _refuse  # noqa: N815

    def log_message(self, fmt: str, *args) -> None:  # method, path, status only
        sys.stderr.write(f"{self.log_date_time_string()} {self.command} {urlparse(self.path).path} "
                         f"{args[1] if len(args) > 1 else ''}\n")


def main(argv: list[str] | None = None) -> int:
    import argparse
    from .. import pack as packs
    ap = argparse.ArgumentParser(prog="python -m sre_core.observer")
    ap.add_argument("--pack", type=Path, required=True)
    ap.add_argument("--token-file", type=Path, required=True)
    ap.add_argument("--expected-jobs", default="", help="comma list of launchd labels /metrics expects loaded")
    ap.add_argument("--fixtures", type=Path, help="serve /v1 from this directory (evals), never the live host")
    ap.add_argument("--port", type=int, help="listen here instead of the pack's port (only with --fixtures)")
    ap.add_argument("--bind", default=os.environ.get("OBSERVER_BIND", "127.0.0.1"),
                    help="listen address (0.0.0.0 inside a cluster; the bearer token still guards /v1)")
    args = ap.parse_args(argv)
    if args.bind not in ("127.0.0.1", "0.0.0.0"):
        ap.error("--bind must be 127.0.0.1 or 0.0.0.0")
    if args.port is not None and args.fixtures is None:
        ap.error("--port is only for --fixtures (the live observer listens on the pack's port)")
    config.configure(packs.load(args.pack, files=False), token_file=args.token_file, fixtures=args.fixtures,
                     expected_jobs=tuple(j for j in args.expected_jobs.split(",") if j), pack_dir=args.pack.parent)
    if args.port is not None:
        config.PORT = args.port
    token = config.TOKEN_FILE.read_text().strip() if config.TOKEN_FILE.exists() else ""
    if len(token) < 32:
        sys.stderr.write(f"ops-observer: token file {config.TOKEN_FILE} missing or too short; refusing to start\n")
        return 1
    Handler.token = token
    server = ThreadingHTTPServer((args.bind, config.PORT), Handler)
    sys.stderr.write(f"ops-observer listening on {args.bind}:{config.PORT}\n")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
