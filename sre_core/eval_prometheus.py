"""Prometheus for the eval: a case's frozen series in a real, temporary Prometheus (docs/ADOPTING.md, "Run the eval").

A case may carry, under `fixtures`:

  "history": {"state": {"<fingerprint>": {"alertname", "status", "issue", "opened_at", "resolved_at", ...}},
              "investigations": [{"kind", "key", "at", "model", "ok", "prompt", "answer", "tool_calls"}]}
      the bridge's incident memory as it writes it (history/state.json and investigations/); the fixtures observer
      answers /v1/incidents* and /v1/investigations with the bridge's own code over it (bridge.lib.history);

  "prometheus": {"<metric>": [{"labels": {...}, "value": 1, "history": [["now-6h", 0], ["now-1h", 1]]}]}
      series as a scrape would have recorded them: a constant `value`, or a step function over `history`
      (`now-3d2h`, ISO times, or epoch seconds; a None value is a gap);
  "prometheus_queries": {"<PromQL>": [{"labels": {...}, "value": 0.98}]}
      answers pinned for a query the frozen series cannot answer (whitespace-insensitive).

The runner writes the series as OpenMetrics, backfills them with `promtool tsdb create-blocks-from openmetrics` into
a fresh container of the pinned Prometheus image (images.json) with `--network none`, and removes it after the case
(also on failure). The fixtures observer answers HolmesGPT's /api/v1 calls: pinned queries first, /rules and /alerts
from the pack's and the core's rules with the case's alert firing, everything else through `podman exec ... wget`
inside that container, so PromQL is Prometheus's own.

Deterministic time: a case with series is anchored at its `anchor`, else its alert's startsAt; every ISO time in its
fixtures and its alert, and every `*_timestamp_seconds` sample, moves by (run start - anchor), and `now-…` in a
history resolves against the run start. Cases without series are left exactly as written.
Standard library only (podman through subprocess).
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
import re
import subprocess
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Callable

SERIES_KEYS = ("prometheus", "prometheus_queries", "history")   # fixtures keys that are not observer routes
HISTORY_FILE = "history.json"                          # the bridge's frozen incident memory (eval)
CONTAINER_FILE = "prometheus.container"                 # in the fixtures dir: the active case's Prometheus
QUERIES_FILE = "prometheus_queries.json"
RULES_FILE = "prometheus_rules.json"
SCRAPE, COARSE, FINE = 30, 300, 2 * 3600                # sample every 30 s for the last 2 h, every 5 min before
BACKFILL, MAX_BACKFILL, FUTURE = 6 * 3600, 35 * 86400, 600
PROXIED = re.compile(r"^/api/v1/(query|query_range|series|labels|label/[A-Za-z_][A-Za-z0-9_]*/values|metadata"
                     r"|status/buildinfo)$")
POSTABLE = re.compile(r"^/api/v1/(query|query_range|series|labels)$")
_REL = re.compile(r"^(now|today)(?:-((?:\d+[dhm])+))?$")
_UNITS = {"d": "days", "h": "hours", "m": "minutes"}
_ISO = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})")
_COMPACT = re.compile(r"\b(\d{8}T\d{6})Z\b")
_DUR = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}
_METRIC = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def has_series(case: dict[str, Any]) -> bool:
    """A case that carries time-bearing state (series, pinned queries or the bridge's incident memory): its clock moves."""
    fx = case.get("fixtures") or {}
    return bool(fx.get("prometheus") or fx.get("prometheus_queries") or fx.get("history"))


# ── time ─────────────────────────────────────────────────────────────────────────────────────────────────────

def resolve_times(value: Any, now: dt.datetime) -> Any:
    """`now-3d2h` -> ISO UTC time, `today-1d` -> ISO date, recursively; anything else unchanged."""
    if isinstance(value, dict):
        return {k: resolve_times(v, now) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_times(v, now) for v in value]
    m = _REL.match(value) if isinstance(value, str) else None
    if not m:
        return value
    delta = dt.timedelta()
    for n, unit in re.findall(r"(\d+)([dhm])", m.group(2) or ""):
        delta += dt.timedelta(**{_UNITS[unit]: int(n)})
    t = now - delta
    return t.date().isoformat() if m.group(1) == "today" else t.isoformat(timespec="seconds")


def anchor(case: dict[str, Any]) -> dt.datetime | None:
    raw = case.get("anchor") or (case.get("alert") or {}).get("startsAt")
    if not raw:
        return None
    return dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def _shift_iso(text: str, delta: dt.timedelta) -> str:
    def iso(m: re.Match[str]) -> str:
        t = dt.datetime.fromisoformat(m.group(1) + (m.group(2) or "") + m.group(3).replace("Z", "+00:00"))
        return (t + delta).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + (m.group(2) or "") + "Z"

    def compact(m: re.Match[str]) -> str:
        t = dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=dt.timezone.utc)
        return (t + delta).strftime("%Y%m%dT%H%M%SZ")
    return _COMPACT.sub(compact, _ISO.sub(iso, text))


def shift_times(value: Any, delta: dt.timedelta, key: str = "") -> Any:
    """Every ISO time inside any string, and every `*_timestamp_seconds` sample, moved by delta."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if key == "prometheus" and str(k).endswith("_timestamp_seconds") and isinstance(v, list):
                out[k] = [{**s, "value": float(s.get("value", 0)) + delta.total_seconds(),
                           **({"history": [[shift_times(t, delta), None if x is None else float(x) + delta.total_seconds()]
                                           for t, x in s["history"]]} if s.get("history") else {})} for s in v]
            else:
                out[k] = shift_times(v, delta, str(k))
        return out
    if isinstance(value, list):
        return [shift_times(v, delta, key) for v in value]
    if isinstance(value, str):
        return _shift_iso(value, delta)
    return value


def anchored(case: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    """The case as the run sees it: a case with series moved to `now` (its alert and fixtures), its histories'
    `now-…` resolved against `now`. A case without series is returned unchanged."""
    if not has_series(case):
        return case
    out = copy.deepcopy(case)
    at = anchor(case)
    if at is not None:
        delta = now - at
        out["fixtures"] = shift_times(out.get("fixtures") or {}, delta)
        if out.get("alert"):
            out["alert"] = shift_times(out["alert"], delta)
    fx = out.get("fixtures") or {}
    for key in ("prometheus", "history"):          # `now-…` in series and in the bridge's records: this run's clock
        if fx.get(key):
            fx[key] = resolve_times(fx[key], now)
    return out


# ── series -> OpenMetrics ─────────────────────────────────────────────────────────────────────────────────────

def _abs_time(value: Any, now: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    s = str(value)
    if _REL.match(s):
        s = resolve_times(s, dt.datetime.fromtimestamp(now, dt.timezone.utc))
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class Series:
    """A constant `value`, or a step function over `history` (None = absent at that time)."""

    def __init__(self, labels: dict[str, str], value: Any, history: list | None, now: float) -> None:
        self.labels = labels
        pts = [(_abs_time(t, now), None if v is None else float(v)) for t, v in (history or [])]
        self.points = sorted(pts, key=lambda p: p[0]) if pts else [(-math.inf, float(value))]

    def at(self, t: float) -> float | None:
        cur = None
        for ts, v in self.points:
            if ts <= t:
                cur = v
        return cur


def _fmt(v: float) -> str:
    if math.isnan(v):
        return "NaN"
    if math.isinf(v):
        return "+Inf" if v > 0 else "-Inf"
    return repr(int(v)) if float(v).is_integer() and abs(v) < 1e15 else repr(v)


def _labels(labels: dict[str, str]) -> str:
    def esc(v: Any) -> str:
        return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    inner = ",".join(f'{k}="{esc(v)}"' for k, v in sorted(labels.items()) if k != "__name__")
    return "{" + inner + "}" if inner else ""


def series(fixtures: dict[str, Any], now: float) -> dict[str, list[Series]]:
    out: dict[str, list[Series]] = {}
    for name, rows in (fixtures.get("prometheus") or {}).items():
        if not _METRIC.match(str(name)):
            raise ValueError(f"prometheus fixture: bad metric name {name!r}")
        for r in rows or []:
            labels = {str(k): str(v) for k, v in (r.get("labels") or {}).items()}
            if not all(_LABEL.match(k) for k in labels):
                raise ValueError(f"prometheus fixture {name}: bad label name in {sorted(labels)}")
            out.setdefault(name, []).append(Series(labels, r.get("value", 0), r.get("history"), now))
    return out


def openmetrics(data: dict[str, list[Series]], now: float) -> tuple[str, int]:
    """The series as scraped samples (OpenMetrics text) and the block length in hours that holds them."""
    lines: list[str] = []
    lo = hi = None
    for name in sorted(data):
        for s in data[name]:
            first = min((ts for ts, _ in s.points if math.isfinite(ts)), default=now)
            start = max(min(first - COARSE, now - BACKFILL), now - MAX_BACKFILL)
            t = math.floor(start / COARSE) * COARSE
            sel = name + _labels(s.labels)
            while t <= now + FUTURE:
                v = s.at(t)
                if v is not None:
                    lines.append(f"{sel} {_fmt(v)} {int(t)}")
                    lo, hi = (t if lo is None else min(lo, t)), (t if hi is None else max(hi, t))
                t += SCRAPE if t >= now - FINE else COARSE
    hours = 2 if lo is None else max(2, 2 * math.ceil((hi - lo) / 7200 + 1))
    return "\n".join(lines + ["# EOF"]) + "\n", hours


# ── the temporary Prometheus ──────────────────────────────────────────────────────────────────────────────────

def start(name: str, image: str, text: str, hours: int, podman: Callable[[list[str]], Any]) -> None:
    """A fresh Prometheus holding exactly `text`, no network (queries arrive through `podman exec`). Raises with
    promtool's message when the data is rejected (a fixture bug). The caller always calls stop()."""
    if "@sha256:" not in image:
        raise ValueError("the eval Prometheus image must be pinned by digest (images.json)")
    load = "" if text.strip() == "# EOF" else (
        f"promtool tsdb create-blocks-from openmetrics --max-block-duration={hours}h /tmp/data.om /prometheus "
        ">/tmp/promtool.log 2>&1 || { cat /tmp/promtool.log; exit 3; }; ")
    script = (load + "printf 'global: {}\\n' >/tmp/p.yml; exec prometheus --config.file=/tmp/p.yml "
              "--storage.tsdb.path=/prometheus --storage.tsdb.retention.time=3650d --web.listen-address=127.0.0.1:9090")
    r = podman(["podman", "create", "--name", name, "--network", "none", "--user", "0", "--tmpfs", "/prometheus",
                "--label", "sre-core.eval=prometheus", "--entrypoint", "sh", image, "-c", script])
    if r.returncode != 0:
        raise RuntimeError(f"podman create (eval Prometheus) failed: {(r.stderr or '').strip()[-300:]}")
    with tempfile.TemporaryDirectory() as tmp:           # podman cp streams it: works through podman-remote too
        f = Path(tmp) / "data.om"
        f.write_text(text)
        r = podman(["podman", "cp", str(f), f"{name}:/tmp/data.om"])
        if r.returncode != 0:
            raise RuntimeError(f"podman cp (eval Prometheus) failed: {(r.stderr or '').strip()[-300:]}")
    r = podman(["podman", "start", name])
    if r.returncode != 0:
        raise RuntimeError(f"podman start (eval Prometheus) failed: {(r.stderr or '').strip()[-300:]}")


def ready(name: str, podman: Callable[[list[str]], Any]) -> bool:
    r = podman(["podman", "exec", name, "wget", "-q", "-O", "-", "http://127.0.0.1:9090/-/ready"])
    if r.returncode == 0:
        return True
    state = podman(["podman", "inspect", "-f", "{{.State.Status}}", name])
    if (state.stdout or "").strip() in ("exited", "stopped"):
        logs = podman(["podman", "logs", name])
        raise RuntimeError(f"eval Prometheus exited: {((logs.stdout or '') + (logs.stderr or '')).strip()[-1500:]}")
    return False


def stop(name: str, podman: Callable[[list[str]], Any]) -> None:
    podman(["podman", "rm", "-f", "-t", "0", name])


# ── answering /api/v1 (the fixtures observer) ─────────────────────────────────────────────────────────────────

def _bad(msg: str) -> dict[str, Any]:
    return {"status": "error", "errorType": "bad_data",
            "error": f"{msg} [eval: this query cannot be answered from the frozen incident; pin it under "
                     "fixtures.prometheus_queries in the case]"}


def _ts(value: str | None, default: float) -> float:
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _duration(text: str) -> float:
    return sum(int(n) * _DUR[u] for n, u in re.findall(r"(\d+)(ms|[smhdwy])", text))


def pinned_answer(pinned: dict[str, list[dict[str, Any]]], path: str, q: dict[str, str], now: float) -> dict | None:
    norm = {re.sub(r"\s+", "", k): v for k, v in pinned.items()}
    rows = norm.get(re.sub(r"\s+", "", q.get("query", ""))) if q.get("query") else None
    if rows is None:
        return None
    if path.endswith("/query"):
        t = _ts(q.get("time"), now)
        return {"status": "success", "data": {"resultType": "vector", "result": [
            {"metric": r.get("labels") or {}, "value": [t, _fmt(float(r["value"]))]} for r in rows]}}
    if path.endswith("/query_range"):
        lo, hi = _ts(q.get("start"), now - 3600), _ts(q.get("end"), now)
        raw = str(q.get("step") or "")
        step = _duration(raw) if raw and not raw.replace(".", "").isdigit() else float(raw or 0) or (hi - lo) / 10
        if step <= 0 or (hi - lo) / step > 11000:
            return _bad("exceeded maximum resolution of 11,000 points per timeseries")
        ts = [lo + i * step for i in range(int((hi - lo) // step) + 1)]
        return {"status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": r.get("labels") or {}, "values": [[t, _fmt(float(r["value"]))] for t in ts]} for r in rows]}}
    return None


def rule_groups(groups: list[dict[str, Any]], firing: str) -> list[dict[str, Any]]:
    """Prometheus's /api/v1/rules answer for these rule groups, with `firing` (the case's alertname) firing."""
    out = []
    for g in groups:
        rules = []
        for r in g.get("rules") or []:
            if "alert" in r:
                rules.append({"name": r["alert"], "query": r.get("expr", ""), "type": "alerting", "health": "ok",
                              "state": "firing" if r["alert"] == firing else "inactive",
                              "labels": r.get("labels") or {}, "annotations": r.get("annotations") or {},
                              "duration": _duration(str(r.get("for", "0s"))) if r.get("for") else 0})
            else:
                rules.append({"name": r.get("record", ""), "query": r.get("expr", ""), "type": "recording",
                              "health": "ok", "labels": r.get("labels") or {}})
        out.append({"name": g.get("name", ""), "file": g.get("file", "rules"), "interval": 30, "rules": rules})
    return out


def answer(fixtures: Path, path: str, q: dict[str, str], now: float, alerts: list[dict[str, Any]],
           podman: Callable[[list[str]], Any]) -> dict[str, Any]:
    """The fixtures observer's answer to Prometheus's HTTP API for the active case."""
    qf = fixtures / QUERIES_FILE
    pinned = pinned_answer(json.loads(qf.read_text()) if qf.is_file() else {}, path, q, now)
    if pinned is not None:
        return pinned
    if path == "/api/v1/rules":
        rf = fixtures / RULES_FILE
        return {"status": "success", "data": {"groups": json.loads(rf.read_text()) if rf.is_file() else []}}
    if path == "/api/v1/alerts":
        return {"status": "success", "data": {"alerts": [
            {"labels": a.get("labels") or {}, "annotations": a.get("annotations") or {}, "state": "firing",
             "activeAt": a.get("startsAt")} for a in alerts]}}
    if not PROXIED.match(path):
        return {"status": "success", "data": []}
    cf = fixtures / CONTAINER_FILE
    if not cf.is_file():                               # a case without series: Prometheus is empty
        empty: Any = {"resultType": "matrix" if path.endswith("query_range") else "vector", "result": []} \
            if path.endswith(("/query", "/query_range")) else []
        return {"status": "success", "data": empty}
    name = cf.read_text().strip()
    body = urllib.parse.urlencode(sorted(q.items()))
    url = f"http://127.0.0.1:9090{path}"
    argv = ["podman", "exec", name, "wget", "-q", "-O", "-"]
    argv += ["--header", "Content-Type: application/x-www-form-urlencoded", "--post-data", body, url] \
        if POSTABLE.match(path) else [f"{url}?{body}" if body else url]
    r = podman(argv)
    if r.returncode != 0:
        return _bad("Prometheus rejected the query (bad PromQL or an unknown function)")
    try:
        return json.loads(r.stdout or "{}")
    except ValueError:
        return _bad("Prometheus returned no JSON")


def groups_from(files: dict[str, str]) -> list[dict[str, Any]]:
    """Rule groups from rendered rule files (prometheus/rules/*: JSON, or YAML when PyYAML is installed, as lint
    reads them), each tagged with the file Prometheus would load it from."""
    from .lint import rule_groups as parse      # noqa: PLC0415 — lint owns the optional YAML reading
    return [{**g, "file": f"/etc/prometheus/rules/{Path(rel).name}"}
            for rel, text in sorted(files.items()) if rel.startswith("prometheus/rules/") for g in parse(text)]
