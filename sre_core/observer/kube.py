"""Read-only Kubernetes view for one product's namespaces (pack observer.namespaces).

Same answers as the Podman commands (`ps`, `inspect`, `logs`, `stats`), so the skills stay. GET only, against
the API server the process can reach: in a cluster that is the injected service account, and the account is
the ceiling (pods, pod logs and events in those namespaces, and nothing else). Secrets are never
requested. Env values are replaced before anything is returned.

A pod is visible when it is in one of the namespaces and its name, or a name it starts with, is one of
observer.pods (the workload the pack owns). Other namespaces on the same cluster stay invisible.
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import config
from . import podman

UsageError = podman.UsageError

_TOKEN = Path(os.environ.get("SRE_KUBE_TOKEN_FILE") or "/var/run/secrets/kubernetes.io/serviceaccount/token")
_CA = Path(os.environ.get("SRE_KUBE_CA_FILE") or "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")


def _api() -> str:
    """The API server: SRE_KUBE_API (an observer in a Podman pod reading the bundled OpenShell gateway's k3s), else
    the in-cluster service."""
    if os.environ.get("SRE_KUBE_API"):
        return os.environ["SRE_KUBE_API"].rstrip("/")
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    if not host:
        raise UsageError("no Kubernetes API (KUBERNETES_SERVICE_HOST is unset)")
    return f"https://{host}:{port}"


def _request(path: str) -> Any:
    """GET one API path. Tests replace this. Error text is the status only: bodies can echo tokens."""
    req = urllib.request.Request(_api() + path, method="GET")
    token = _TOKEN.read_text().strip() if _TOKEN.is_file() else ""
    if not token:
        raise UsageError("no service-account token")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    ctx = ssl.create_default_context(cafile=str(_CA)) if _CA.is_file() else ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise UsageError(f"kubernetes API HTTP {exc.code}") from None
    except OSError as exc:
        raise UsageError(f"kubernetes API unreachable ({type(exc).__name__})") from None
    text = raw.decode("utf-8", "replace") if raw else ""
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return text  # pod logs are plain text


_get: Callable[[str], Any] = _request


def _workload(pod: dict) -> str | None:
    """The pack workload this pod belongs to, or None when the pack does not own it."""
    meta = pod.get("metadata") or {}
    name = str(meta.get("name") or "")
    labels = meta.get("labels") or {}
    wanted = config.PODS
    if name in wanted:
        return name
    for label in (labels.get("app"), labels.get("app.kubernetes.io/name")):
        if label in wanted:
            return str(label)
    for w in wanted:
        if name.startswith(w + "-"):
            return w
    return None


def _pods() -> list[tuple[str, str, dict]]:
    """(namespace, workload, pod) for every pod the pack owns."""
    out = []
    for ns in config.NAMESPACES:
        data = _get(f"/api/v1/namespaces/{ns}/pods")
        if not isinstance(data, dict):
            raise UsageError("kubernetes API returned no pod list")
        for pod in data.get("items") or []:
            if not isinstance(pod, dict):
                continue
            workload = _workload(pod)
            if workload:
                out.append((ns, workload, pod))
    return out


def _status(pod: dict, container: str) -> dict:
    for st in (pod.get("status") or {}).get("containerStatuses") or []:
        if st.get("name") == container:
            return st
    return {}


def _state(st: dict) -> tuple[str, str, int | None, bool]:
    """(phase, reason, exit code, oom) from a containerStatus."""
    state = st.get("state") or {}
    if "running" in state:
        return "running", "Running", None, False
    if "waiting" in state:
        w = state["waiting"] or {}
        last = (st.get("lastState") or {}).get("terminated") or {}
        return "waiting", str(w.get("reason") or "Waiting"), last.get("exitCode"), last.get("reason") == "OOMKilled"
    term = state.get("terminated") or (st.get("lastState") or {}).get("terminated") or {}
    return "terminated", str(term.get("reason") or "Terminated"), term.get("exitCode"), bool(term.get("reason") == "OOMKilled")


def _containers(pod: dict) -> list[str]:
    return [str(c.get("name")) for c in (pod.get("spec") or {}).get("containers") or [] if c.get("name")]


def _key(pod_name: str, container: str, alone: bool) -> str:
    """The name ps returns and logs/inspect accept. One container keeps the pod name."""
    name = pod_name if alone else f"{pod_name}.{container}"
    if not podman.NAME_RE.match(name):
        raise UsageError(f"cannot name container {name!r}")
    return name


def _index() -> dict[str, tuple[str, str, str, dict]]:
    """visible name -> (namespace, workload, container, pod)."""
    found: dict[str, tuple[str, str, str, dict]] = {}
    for ns, workload, pod in _pods():
        pname = str((pod.get("metadata") or {}).get("name") or "")
        containers = _containers(pod)
        for cname in containers:
            found[_key(pname, cname, len(containers) == 1)] = (ns, workload, cname, pod)
    return found


def _argv(spec: dict) -> list[str]:
    """The container's start command, which is the template a rollout would run again."""
    raw = list(spec.get("command") or []) + list(spec.get("args") or [])
    return [str(part) for part in raw if isinstance(part, (str, int))]


def _readiness(spec: dict) -> list[str]:
    """The readiness exec, when the pod has one. HTTP and TCP probes are named, not fetched."""
    probe = spec.get("readinessProbe") or {}
    if "exec" in probe:
        return [str(part) for part in (probe.get("exec") or {}).get("command") or [] if isinstance(part, str)]
    if "httpGet" in probe:
        return ["httpGet"]
    if "tcpSocket" in probe:
        return ["tcpSocket"]
    return []


def _env(pod: dict, container: str) -> list[str]:
    spec = next((c for c in (pod.get("spec") or {}).get("containers") or [] if c.get("name") == container), {})
    out = []
    for item in spec.get("env") or []:
        key = str(item.get("name") or "")
        if key:
            out.append(f"{key}=[REDACTED]")
    return out


def cmd_ps() -> str:
    rows = []
    for name, (_ns, workload, cname, pod) in sorted(_index().items()):
        st = _status(pod, cname)
        phase, reason, code, _oom = _state(st)
        spec = next((c for c in (pod.get("spec") or {}).get("containers") or [] if c.get("name") == cname), {})
        rows.append({"Name": name, "PodName": workload, "Container": cname, "Namespace": _ns,
                     "State": phase, "Status": reason, "Ready": bool(st.get("ready")),
                     "Image": spec.get("image") or "",
                     "ExitCode": 0 if code is None else code, "Restarts": int(st.get("restartCount") or 0)})
    return json.dumps(rows, indent=1)


def cmd_inspect(name: str) -> str:
    ns, _workload, cname, pod = _lookup(name)
    st = _status(pod, cname)
    phase, reason, code, oom = _state(st)
    spec = next((c for c in (pod.get("spec") or {}).get("containers") or [] if c.get("name") == cname), {})
    mounts = []
    for m in (pod.get("spec") or {}).get("volumes") or []:
        dest = m.get("name") or ""
        secret = "secret" in m
        mounts.append({"Name": dest, "Source": "[REDACTED secret mount]" if secret else dest})
    body = [{"Name": name, "Namespace": ns, "RestartCount": int(st.get("restartCount") or 0),
             "State": {"Status": phase, "Reason": reason, "Ready": bool(st.get("ready")),
                       "ExitCode": 0 if code is None else code, "OOMKilled": oom},
             "Config": {"Image": spec.get("image") or "", "Command": _argv(spec),
                        "Readiness": _readiness(spec), "Env": _env(pod, cname)},
             "Mounts": mounts}]
    return podman.redact(json.dumps(body, indent=1))


def _lookup(name: str) -> tuple[str, str, str, dict]:
    if not podman.NAME_RE.match(name or ""):
        raise UsageError("invalid container name")
    found = _index()
    if name not in found:
        raise UsageError(f"unknown container {name!r} (see `ps`)")
    return found[name]


def cmd_logs(name: str, tail: str = "100", since: str | None = None) -> str:
    if not tail.isdigit() or not 1 <= int(tail) <= podman.MAX_TAIL:
        raise UsageError(f"tail must be 1..{podman.MAX_TAIL}")
    if since:
        m = podman.SINCE_RE.match(since)
        if not m or int(m.group(1)) * podman._UNIT[m.group(2)] > podman.MAX_SINCE_SECONDS:
            raise UsageError("since must look like 30m / 6h and be <= 24h")
    ns, _workload, cname, pod = _lookup(name)
    pname = str((pod.get("metadata") or {}).get("name") or "")
    st = _status(pod, cname)
    path = f"/api/v1/namespaces/{ns}/pods/{pname}/log?container={cname}&tailLines={int(tail)}"
    if since:
        m = podman.SINCE_RE.match(since)
        path += f"&sinceSeconds={int(m.group(1)) * podman._UNIT[m.group(2)]}"  # validated above
    current = _log(path)
    previous = ""
    if int(st.get("restartCount") or 0) > 0:
        previous = _log(path + "&previous=true")
    text = current
    if previous and previous.strip() != current.strip():
        text = f"{current.rstrip()}\n--- previous container ---\n{previous}"
    return podman.redact(text if text.endswith("\n") or not text else text + "\n")


def _log(path: str) -> str:
    """Pod logs are text. A 400 (no previous container) is an empty log, not an error."""
    try:
        data = _get(path)
    except UsageError as exc:
        if "HTTP 400" in str(exc) or "HTTP 404" in str(exc):
            return ""
        raise
    return data if isinstance(data, str) else ""


def cmd_stats() -> str:
    """One sample from metrics.k8s.io when the account may read it. Empty when it may not."""
    rows = []
    cached: dict[str, Any] = {}
    for name, (ns, _workload, cname, pod) in sorted(_index().items()):
        if ns not in cached:
            try:
                cached[ns] = _get(f"/apis/metrics.k8s.io/v1beta1/namespaces/{ns}/pods")
            except UsageError:
                return json.dumps([])
        pname = str((pod.get("metadata") or {}).get("name") or "")
        usage = _metric(cached[ns], pname, cname)
        if usage:
            rows.append({"Name": name, "CPU": usage[0], "MemUsage": usage[1]})
    return json.dumps(rows, indent=1)


def _metric(data: dict, pod_name: str, container: str) -> tuple[str, str] | None:
    if not isinstance(data, dict):
        return None
    for item in data.get("items") or []:
        if (item.get("metadata") or {}).get("name") != pod_name:
            continue
        for c in item.get("containers") or []:
            if c.get("name") == container:
                u = c.get("usage") or {}
                return str(u.get("cpu") or ""), str(u.get("memory") or "")
    return None


def cmd_events() -> str:
    """Recent events for the pack's workloads. A 403 is an empty explanation, not another project's events."""
    visible: set[tuple[str, str]] = set()
    for name, (ns, workload, _cname, pod) in _index().items():
        visible.add((ns, name))
        visible.add((ns, workload))
        visible.add((ns, str((pod.get("metadata") or {}).get("name") or "")))
    rows = []
    for ns in config.NAMESPACES:
        try:
            data = _get(f"/api/v1/namespaces/{ns}/events")
        except UsageError as exc:
            if "HTTP 403" in str(exc):
                return json.dumps([{"error": "events are not visible to this account"}])
            raise
        for item in (data.get("items") or []) if isinstance(data, dict) else []:
            obj = item.get("involvedObject") or {}
            oname = str(obj.get("name") or "")
            owned = (ns, oname) in visible or any(oname == pod or oname.startswith(pod + "-") for pod in config.PODS)
            if not owned:
                continue
            rows.append({"namespace": ns, "object": oname, "type": str(item.get("type") or ""),
                         "reason": str(item.get("reason") or ""), "count": int(item.get("count") or 0),
                         "message": str(item.get("message") or "")[:400]})
    rows.sort(key=lambda r: (r["namespace"], r["object"], r["reason"]))
    return podman.redact(json.dumps(rows[-30:], indent=1))


def metric_rows() -> list[dict]:
    """[{pod, container, running, restarts, exit_code}] for /metrics. `pod` is the pack workload."""
    out = []
    for name, (_ns, workload, cname, pod) in _index().items():
        st = _status(pod, cname)
        phase, _reason, code, _oom = _state(st)
        out.append({"pod": workload, "container": name, "running": 1 if phase == "running" else 0,
                    "ready": 1 if st.get("ready") else 0,
                    "restarts": int(st.get("restartCount") or 0), "exit_code": 0 if code is None else int(code)})
    return out
