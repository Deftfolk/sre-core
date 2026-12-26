"""Read-only view of the OpenShell platform named in the pack (observer.platform).

GET only, through the same Kubernetes client as the workload view. A sandbox is visible when its
short name is one the pack lists. Other sandboxes on the gateway stay out of the answer. Nothing
here starts, stops, or changes a sandbox.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from . import config
from . import kube
from . import podman

UsageError = podman.UsageError


def _dep(item: dict) -> dict[str, Any]:
    spec, status = item.get("spec") or {}, item.get("status") or {}
    return {"role": item["role"], "namespace": item["namespace"], "name": item["name"],
            "desired": int(spec.get("replicas") or 0), "ready": int(status.get("readyReplicas") or 0)}


def cmd_platform() -> str:
    """Gateway and sandbox-controller deployments: desired and ready replicas."""
    if not config.PLATFORM:
        raise UsageError("this pack has no OpenShell platform to read")
    rows = []
    for dep in config.PLATFORM["deployments"]:
        path = f"/apis/apps/v1/namespaces/{dep['namespace']}/deployments/{dep['name']}"
        try:
            obj = kube._get(path)
        except UsageError as exc:
            rows.append({**_dep({**dep, "spec": {}, "status": {}}), "error": str(exc)})
            continue
        rows.append(_dep({**dep, **obj}))
    return podman.redact(json.dumps(rows, indent=1))


def _short(item: dict) -> str:
    labels = (item.get("metadata") or {}).get("labels") or {}
    return str(labels.get("openshell.ai/sandbox-name") or (item.get("metadata") or {}).get("name") or "")


def _owned(item: dict) -> bool:
    names = config.PLATFORM["sandboxes"]
    meta = item.get("metadata") or {}
    return _short(item) in names or str(meta.get("name") or "") in names


def _phase(item: dict) -> str:
    mode = str((item.get("spec") or {}).get("operatingMode") or "")
    if mode == "Suspended":
        return "Suspended"
    for cond in (item.get("status") or {}).get("conditions") or []:
        if cond.get("type") == "Ready":
            return "Ready" if cond.get("status") == "True" else "NotReady"
    return "Unknown"


def _rows() -> list[dict[str, Any]]:
    if not config.PLATFORM:
        raise UsageError("this pack has no OpenShell platform to read")
    out = []
    for ns in config.PLATFORM["namespaces"]:
        data = kube._get(f"/apis/agents.x-k8s.io/v1beta1/namespaces/{ns}/sandboxes")
        for item in (data.get("items") or []) if isinstance(data, dict) else []:
            if not _owned(item):
                continue
            meta = item.get("metadata") or {}
            labels = meta.get("labels") or {}
            out.append({"name": _short(item), "namespace": ns,
                        "workspace": str(labels.get("openshell.ai/sandbox-workspace") or ""),
                        "phase": _phase(item), "operatingMode": str((item.get("spec") or {}).get("operatingMode") or ""),
                        "pod": str((meta.get("annotations") or {}).get("agents.x-k8s.io/pod-name") or ""),
                        "id": str(labels.get("openshell.ai/sandbox-id") or "")})
    return out


def cmd_sandboxes() -> str:
    return podman.redact(json.dumps(_rows(), indent=1))


def _one(name: str) -> dict[str, Any]:
    if not podman.NAME_RE.match(name or ""):
        raise UsageError("invalid sandbox name")
    hits = [row for row in _rows() if row["name"] == name]
    if len(hits) != 1:
        raise UsageError(f"{'ambiguous' if hits else 'unknown'} sandbox {name!r} (see sandboxes)")
    return hits[0]


def cmd_logs(name: str, tail: str = "100", since: str | None = None) -> str:
    if not tail.isdigit() or not 1 <= int(tail) <= podman.MAX_TAIL:
        raise UsageError(f"tail must be 1..{podman.MAX_TAIL}")
    row = _one(name)
    if not row["pod"]:
        return "no workload pod (the sandbox is suspended or not scheduled)\n"
    path = f"/api/v1/namespaces/{row['namespace']}/pods/{row['pod']}/log?tailLines={int(tail)}"
    if since:
        match = podman.SINCE_RE.match(since)
        if not match or int(match.group(1)) * podman._UNIT[match.group(2)] > podman.MAX_SINCE_SECONDS:
            raise UsageError("since must look like 30m / 6h and be <= 24h")
        path += f"&sinceSeconds={int(match.group(1)) * podman._UNIT[match.group(2)]}"
    try:
        text = kube._get(path)
    except UsageError as exc:
        if "HTTP 400" in str(exc) or "HTTP 404" in str(exc):
            return ""
        raise
    body = text if isinstance(text, str) else ""
    return podman.redact(body if body.endswith("\n") or not body else body + "\n")


def cmd_denials(name: str, since: str | None = None) -> str:
    """Supervisor log lines that record a policy DENIED. Empty when the supervisor has none."""
    row = _one(name)
    if not row["id"]:
        return "no denials\n"
    window = since or "30m"
    match = podman.SINCE_RE.match(window)
    if not match or int(match.group(1)) * podman._UNIT[match.group(2)] > podman.MAX_SINCE_SECONDS:
        raise UsageError("since must look like 30m / 6h and be <= 24h")
    seconds = int(match.group(1)) * podman._UNIT[match.group(2)]
    selector = quote(f"openshell.ai/sandbox-id={row['id']},openshell.ai/boundary-role=supervisor", safe="")
    found = kube._get(f"/api/v1/namespaces/{row['namespace']}/pods?labelSelector={selector}")
    items = (found.get("items") or []) if isinstance(found, dict) else []
    if len(items) != 1:
        return "no denials\n"
    pod = str((items[0].get("metadata") or {}).get("name") or "")
    try:
        text = kube._get(f"/api/v1/namespaces/{row['namespace']}/pods/{pod}/log?tailLines=300&sinceSeconds={seconds}")
    except UsageError:
        return "no denials\n"
    lines = [ln for ln in (text if isinstance(text, str) else "").splitlines() if " DENIED " in ln]
    return podman.redact("\n".join(lines[-podman.MAX_TAIL:]) + "\n") if lines else "no denials\n"


def metric_lines() -> list[str]:
    """__P__ sandbox series. observer_openshell_up is 0 when the API cannot be read."""
    try:
        rows = _rows()
    except UsageError:
        return ["__P__observer_openshell_up 0"]
    lines = ["__P__observer_openshell_up 1"]
    for row in rows:
        lab = f'sandbox="{row["name"]}",workspace="{row["workspace"]}"'
        lines.append(f'__P__sandbox_ready{{{lab}}} {1 if row["phase"] == "Ready" else 0}')
    for dep in _deployment_rows():
        up = 1 if dep["desired"] >= 1 and dep["ready"] == dep["desired"] else 0
        lines.append(
            f'__P__platform_ready{{role="{dep["role"]}",namespace="{dep["namespace"]}",name="{dep["name"]}"}} {up}')
    return lines


def _deployment_rows() -> list[dict[str, Any]]:
    """Desired and ready replicas for each deployment the pack named. An unreadable one counts as not ready."""
    if not config.PLATFORM:
        return []
    rows = []
    for dep in config.PLATFORM["deployments"]:
        path = f"/apis/apps/v1/namespaces/{dep['namespace']}/deployments/{dep['name']}"
        try:
            rows.append(_dep({**dep, **(kube._get(path) or {})}))
        except UsageError:
            rows.append(_dep({**dep, "spec": {}, "status": {}}))
    return rows
