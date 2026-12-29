#!/usr/bin/env python3
"""Prometheus metrics for the ops-observer's GET /metrics (host, read-only).

Per container of this stack (pack observer.pods, infra containers excluded):
  <prefix>_container_running{pod,container}             1 running, else 0
  <prefix>_container_restarts_total{pod,container}      podman's restart count
  <prefix>_container_exit_code{pod,container}           last exit code
  <prefix>_container_memory_bytes{pod,container}        podman stats MemUsage
  <prefix>_container_memory_limit_bytes{pod,container}  podman stats MemLimit
Per stack pod:
  <prefix>_pod_running{pod}                             1 if any of its containers runs
Per host launchd job (<label prefix>*, `launchctl list`, read-only):
  <prefix>_host_job_loaded{label}                       1 loaded; 0 expected (--expected-jobs) but not loaded
  <prefix>_host_job_running{label}                      1 if it has a PID now
  <prefix>_host_job_last_exit_status{label}             launchd's last exit status (negative = signal)
Host-job textfiles (*.prom in the pack's observer textfile_dir under its state root), e.g.
  <prefix>_restore_drill_* (restore drill), <prefix>_ops_review_* (weekly ops review),
  <prefix>_local_pager_* and every periodic job's heartbeat <prefix>_host_job_{first_run,last_run,
  last_success,busy_until}_timestamp_seconds / _stale_after_seconds{label} (<prefix>_host.py):
  only `<prefix>_` families, well-formed sample lines, 64 KiB per file; anything else is dropped.
  Several files carry the same heartbeat families: the output is regrouped so each family appears
  once, with one HELP/TYPE (the exposition format requires it), and a duplicate series is dropped.
Self heartbeat (the same families, label <label prefix>ops-observer): last_success = the last
  render in which both podman and launchctl answered (stale after 5 min).
Self:
  <prefix>_observer_podman_up                           1 if `podman ps` worked on this scrape
  <prefix>_observer_launchctl_up                        1 if `launchctl list` worked
  <prefix>_sandbox_ready / _restarts_total / _denials_15m{sandbox}  OpenShell agent sandboxes
  <prefix>_observer_openshell_up                        1 if the OpenShell CLI answered

Values only: no env, no log text, no image digests, no secrets. Same data Prometheus serves on
its own loopback API once scraped, so /metrics needs no bearer token (see server.py).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time

from . import config
from . import openshell as openshell_ro
from . import platform as platform_ro
from . import podman as podman_ro

LAUNCHCTL = "launchctl"
P = "__P__"          # metric names are written with this marker; render() writes the pack's <metric_prefix>_


def label_re() -> re.Pattern:
    return re.compile(rf"^{re.escape(config.LABEL_PREFIX)}[A-Za-z0-9_.-]{{1,80}}$")


def _named(text: str) -> str:
    return text.replace(P, config.METRIC_PREFIX + "_")
CACHE_SECONDS = 10

TEXTFILE_MAX = 64 * 1024
def _text_sample() -> re.Pattern:
    return re.compile(rf'^{config.METRIC_PREFIX}_[a-z0-9_]+(\{{[a-z_]+="[^"\\\n]*"(,[a-z_]+="[^"\\\n]*")*\}})? -?[0-9.eE+-]+$')


def _text_meta() -> re.Pattern:
    return re.compile(rf"^# (HELP|TYPE) {config.METRIC_PREFIX}_[a-z0-9_]+ .{{1,200}}$")
SELF_STALE_AFTER = 300
_started = time.time()
_last_ok: float | None = None


def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _line(name: str, labels: dict[str, str], value: float) -> str:
    lab = ",".join(f'{k}="{_esc(v)}"' for k, v in sorted(labels.items()))
    return f"{name}{{{lab}}} {_num(value)}" if lab else f"{name} {_num(value)}"


def _int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def container_rows() -> list[dict]:
    """[{pod, container, running, restarts, exit_code}] of this stack (raises when the runtime cannot be read)."""
    if config.NAMESPACES:
        from . import kube
        return kube.metric_rows()
    out = []
    for r in podman_ro._stack_rows():
        out.append({"pod": r.get("PodName") or "", "container": podman_ro._name(r),
                    "running": 1 if str(r.get("State", "")).lower() == "running" else 0,
                    "restarts": _int(r.get("Restarts")), "exit_code": _int(r.get("ExitCode"))})
    return out


def memory_by_name(names: set[str]) -> dict[str, tuple[int, int]]:
    """{container: (usage bytes, limit bytes)} from one `podman stats` sample (stack only)."""
    raw = podman_ro._run([podman_ro.PODMAN, "stats", "--no-stream", "--format", "{{json .}}"])
    out = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        rows = row if isinstance(row, list) else [row]
        for r in rows:
            name = r.get("Name") or r.get("name")
            if name in names:
                out[name] = (_int(r.get("MemUsage")), _int(r.get("MemLimit")))
    return out


def launchd_jobs() -> dict[str, tuple[bool, int]]:
    """{label: (running, last exit status)} for the product's launchd agents (pack label prefix) in the user's domain."""
    proc = subprocess.run([LAUNCHCTL, "list"], capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"launchctl list exited {proc.returncode}")
    jobs = {}
    for line in proc.stdout.splitlines()[1:]:
        parts = line.split("\t") if "\t" in line else line.split()
        if len(parts) != 3 or not label_re().match(parts[2].strip()):
            continue
        pid, status, label = (p.strip() for p in parts)
        jobs[label] = (pid.isdigit(), _int(status))
    return jobs


PMSET = "/usr/bin/pmset"
_BATT = re.compile(r"(\d{1,3})%")


def power_source(text: str | None = None) -> tuple[int, int] | None:
    """(on_battery 0/1, battery percent or -1) from `pmset -g batt`; None if it cannot be read. The host is a
    server: on battery it sleeps (a closed lid always), stopping the whole stack (2026-12-22)."""
    if text is None:
        proc = subprocess.run([PMSET, "-g", "batt"], capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            return None
        text = proc.stdout
    first = (text or "").splitlines()[0] if text else ""
    if "Power" not in first:
        return None
    m = _BATT.search(text)
    return (1 if "Battery Power" in first else 0), (int(m.group(1)) if m else -1)


def render(expected_jobs: tuple[str, ...] | None = None) -> str:
    expected_jobs = config.EXPECTED_JOBS if expected_jobs is None else expected_jobs
    lines: list[str] = []

    def head(name: str, kind: str, help_: str) -> None:
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {kind}")

    try:
        rows = container_rows()
        podman_ok = 1
    except Exception:  # noqa: BLE001 — reported as __P__observer_podman_up 0
        rows, podman_ok = [], 0
    mem: dict[str, tuple[int, int]] = {}
    if rows and not config.NAMESPACES:          # cluster memory comes from metrics.k8s.io, not podman stats
        try:
            mem = memory_by_name({r["container"] for r in rows})
        except Exception:  # noqa: BLE001 — memory is best effort
            mem = {}

    head("__P__observer_podman_up", "gauge", "1 if podman ps worked on this scrape.")
    lines.append(_line("__P__observer_podman_up", {}, podman_ok))
    for name, kind, key, help_ in (
            ("__P__container_running", "gauge", "running", "1 if the container is running."),
            ("__P__container_restarts_total", "counter", "restarts", "Restart count reported by podman."),
            ("__P__container_exit_code", "gauge", "exit_code", "Last exit code reported by podman.")):
        head(name, kind, help_)
        for r in rows:
            lines.append(_line(name, {"pod": r["pod"], "container": r["container"]}, r[key]))
    if any("ready" in r for r in rows):
        head("__P__container_ready", "gauge", "1 if the container is Ready.")
        for r in rows:
            if "ready" in r:
                lines.append(_line("__P__container_ready", {"pod": r["pod"], "container": r["container"]}, r["ready"]))
    for name, idx, help_ in (("__P__container_memory_bytes", 0, "Memory in use (podman stats)."),
                             ("__P__container_memory_limit_bytes", 1, "Memory limit (podman stats).")):
        head(name, "gauge", help_)
        for r in rows:
            if r["container"] in mem:
                lines.append(_line(name, {"pod": r["pod"], "container": r["container"]}, mem[r["container"]][idx]))
    if podman_ok:
        head("__P__pod_running", "gauge", "1 if any container of the stack pod is running.")
        owned = sorted({r["pod"] for r in rows}) if config.NAMESPACES else sorted(podman_ro.stack_pods())
        for pod in owned:
            up = any(r["running"] for r in rows if r["pod"] == pod)
            lines.append(_line("__P__pod_running", {"pod": pod}, 1 if up else 0))

    # launchd host jobs exist only on a macOS host: in a cluster, or in a container (the observer in the agent's
    # Podman pod), there is no launchctl and nothing about host jobs is reported (not applicable, not down)
    launchd_here = not config.NAMESPACES and shutil.which(LAUNCHCTL) is not None
    if not launchd_here:
        jobs, launchctl_ok = {}, 0
    else:
        try:
            jobs = launchd_jobs()
            launchctl_ok = 1
        except Exception:  # noqa: BLE001
            jobs, launchctl_ok = {}, 0
    if launchd_here:
        head("__P__observer_launchctl_up", "gauge", "1 if launchctl list worked on this scrape.")
        lines.append(_line("__P__observer_launchctl_up", {}, launchctl_ok))
    if launchctl_ok:
        labels = sorted(set(jobs) | set(expected_jobs))
        head("__P__host_job_loaded", "gauge", "1 if the launchd job is loaded.")
        for lb in labels:
            lines.append(_line("__P__host_job_loaded", {"label": lb}, 1 if lb in jobs else 0))
        head("__P__host_job_running", "gauge", "1 if the launchd job has a PID.")
        head_rows = [(lb, jobs[lb]) for lb in labels if lb in jobs]
        for lb, (running, _) in head_rows:
            lines.append(_line("__P__host_job_running", {"label": lb}, 1 if running else 0))
        head("__P__host_job_last_exit_status", "gauge", "launchd's last exit status (negative: signal).")
        for lb, (_, status) in head_rows:
            lines.append(_line("__P__host_job_last_exit_status", {"label": lb}, status))
    try:
        power = power_source()
    except Exception:  # noqa: BLE001 — power is best effort (no battery on a desktop Mac: reported as AC)
        power = None
    if power is not None:
        head("__P__host_on_battery", "gauge", "1 if the host runs on battery (it will sleep; plug it in).")
        lines.append(_line("__P__host_on_battery", {}, power[0]))
        if power[1] >= 0:
            head("__P__host_battery_percent", "gauge", "Battery charge in percent.")
            lines.append(_line("__P__host_battery_percent", {}, power[1]))
    lines.extend(self_heartbeat(bool(podman_ok and (launchctl_ok or not launchd_here))))
    lines.extend(textfile_lines())
    sandbox_lines = platform_ro.metric_lines() if config.PLATFORM else openshell_ro.metrics()
    if sandbox_lines:
        head("__P__sandbox_ready", "gauge", "1 if the OpenShell agent sandbox is Ready.")
        head("__P__sandbox_restarts_total", "counter", "Main-process restarts of the sandbox (OpenShell).")
        head("__P__sandbox_denials_15m", "gauge", "Policy-denied requests in the sandbox, last 15 minutes.")
        head("__P__observer_openshell_up", "gauge", "1 if the OpenShell CLI answered on this scrape.")
        lines.extend(sandbox_lines)
    for name, (fn, help_) in sorted(config.PRODUCT_METRICS.items()):
        try:
            value = float(fn())
        except Exception:  # noqa: BLE001 — a product value that cannot be read is left out, never a failed scrape
            continue
        head(P + name, "gauge", help_)
        lines.append(_line(P + name, {}, value))
    return _named("\n".join(regroup(lines)) + "\n")


def self_heartbeat(ok: bool, now: float | None = None) -> list[str]:
    """The observer's own "last successful cycle": a render that read podman and launchctl."""
    global _last_ok
    t = time.time() if now is None else now
    if ok:
        _last_ok = t
    out = []
    for name, value, help_ in (
            ("__P__host_job_first_run_timestamp_seconds", _started, "Unix time of the first cycle this host job reported."),
            ("__P__host_job_last_run_timestamp_seconds", t, "Unix time of the host job's last finished cycle (ok or not)."),
            ("__P__host_job_last_success_timestamp_seconds", _last_ok, "Unix time of the host job's last cycle that completed its work."),
            ("__P__host_job_stale_after_seconds", SELF_STALE_AFTER, "Seconds without a successful cycle after which the host job is failing."),
            ("__P__host_job_busy_until_timestamp_seconds", 0, "A cycle is running and may run until this Unix time (0 when idle).")):
        if value is None:
            continue
        out += [f"# HELP {name} {help_}", f"# TYPE {name} gauge", _line(name, {"label": config.SELF_LABEL}, int(value))]
    return [_named(x) for x in out]


_SAMPLE_NAME = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)")


def regroup(lines: list[str]) -> list[str]:
    """Each metric family once, in first-seen order: its first HELP and TYPE, then its samples. A
    series (name + labels) seen twice keeps its first sample (Prometheus rejects duplicates)."""
    order: list[str] = []
    meta: dict[str, dict[str, str]] = {}
    samples: dict[str, list[str]] = {}
    seen: set[str] = set()
    for ln in lines:
        if ln.startswith("# "):
            parts = ln.split(" ", 3)
            if len(parts) < 3 or parts[1] not in ("HELP", "TYPE"):
                continue
            name = parts[2]
            if name not in samples:
                order.append(name)
                samples[name] = []
            meta.setdefault(name, {}).setdefault(parts[1], ln)
            continue
        m = _SAMPLE_NAME.match(ln)
        if not m:
            continue
        name = m.group(1)
        if name not in samples:
            order.append(name)
            samples[name] = []
        series = ln.rsplit(" ", 1)[0]
        if series in seen:
            continue
        seen.add(series)
        samples[name].append(ln)
    out: list[str] = []
    for name in order:
        out += [meta[name][k] for k in ("HELP", "TYPE") if k in meta.get(name, {})]
        out += samples[name]
    return out


def textfile_lines(directory: str | None = None) -> list[str]:
    """Validated lines of the host jobs' *.prom files (written atomically by those jobs)."""
    d = directory or str(config.TEXTFILE_DIR)
    out: list[str] = []
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".prom") and not n.startswith("."))
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                text = f.read(TEXTFILE_MAX + 1)
        except (OSError, UnicodeDecodeError):
            continue
        if len(text) > TEXTFILE_MAX:
            continue
        out.extend(ln for ln in text.splitlines() if _text_sample().match(ln) or _text_meta().match(ln))
    return out


_cache_lock = threading.Lock()
_cache: tuple[float, str] = (0.0, "")


def cached_render() -> str:
    """One podman/launchctl sample per CACHE_SECONDS, whoever scrapes."""
    global _cache
    with _cache_lock:
        if time.monotonic() - _cache[0] > CACHE_SECONDS or not _cache[1]:
            _cache = (time.monotonic(), render())
        return _cache[1]
