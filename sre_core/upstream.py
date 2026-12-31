"""Upstream HolmesGPT's own Kubernetes manifests, adapted for a cluster install (install.target openshift or kubernetes).

The install renders them from upstream's Helm chart, pinned by version and sha256 (images.json holmes_chart), with
`helm template`, then passes the documents through these functions. Nothing here writes rules of its own for what
upstream already defines: the reader's ClusterRole and the remediation server are upstream's, changed only where
OpenShift or this install needs it.

- `reader`: upstream's Holmes ClusterRole (templates/holmesgpt-service-account.yaml), bound to the read-only
  ServiceAccount the install creates for HolmesGPT's sandbox. A rule naming core `secrets` is dropped. The account is
  also bound to `cluster-monitoring-view` (Thanos) and to the install's Alertmanager read role.
- `remediation`: upstream's Kubernetes Remediation MCP server (mcpAddons.kubernetesRemediation). Its pinned
  `runAsUser` is removed (OpenShift's restricted-v2 assigns the user), its NetworkPolicy is replaced by one that
  admits the OpenShell gateway's supervisor pods (HolmesGPT connects from there), and with `namespaces` its
  ClusterRole becomes one Role per namespace, so writes reach only those.

PyYAML is required here (the install's Ansible has it); the rest of sre_core does not import this module.
"""

from __future__ import annotations

from typing import Any, Iterable

CLUSTER_SCOPED = frozenset({"nodes", "persistentvolumes", "namespaces", "storageclasses", "clusterroles",
                            "clusterrolebindings", "customresourcedefinitions", "apiservices"})


def load_all(text: str) -> list[dict[str, Any]]:
    import yaml  # noqa: PLC0415 — optional dependency: only the install imports this module
    return [d for d in yaml.safe_load_all(text) if isinstance(d, dict) and d.get("kind")]


def dump_all(docs: Iterable[dict[str, Any]]) -> str:
    import yaml  # noqa: PLC0415
    return yaml.safe_dump_all(list(docs), sort_keys=True)


def _no_secrets(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rules or []:
        if "" in (r.get("apiGroups") or [""]) and "secrets" in (r.get("resources") or []):
            continue
        out.append(r)
    return out


def reader(docs: list[dict[str, Any]], *, name: str, namespace: str, service_account: str,
           alertmanager_role: str = "", monitoring_view: bool = True) -> list[dict[str, Any]]:
    """Upstream's Holmes ClusterRole, renamed `name` and bound to `service_account` in `namespace`, plus (OpenShift,
    `monitoring_view`) `cluster-monitoring-view` (Thanos) and, when named, the install's Alertmanager read role."""
    roles = [d for d in docs if d.get("kind") == "ClusterRole"]
    if not roles:
        raise ValueError("upstream's chart rendered no Holmes ClusterRole")
    role = roles[0]
    role["metadata"] = {"name": name, "labels": {"app.kubernetes.io/part-of": "sre-core"}}
    role["rules"] = _no_secrets(role.get("rules") or [])
    subject = [{"kind": "ServiceAccount", "name": service_account, "namespace": namespace}]
    out = [role, _binding("ClusterRoleBinding", name, "ClusterRole", name, subject)]
    if monitoring_view:
        out.append(_binding("ClusterRoleBinding", f"{name}-monitoring", "ClusterRole", "cluster-monitoring-view", subject))
    if alertmanager_role:
        out.append(_binding("ClusterRoleBinding", f"{name}-alertmanager", "ClusterRole", alertmanager_role, subject))
    return out


def _binding(kind: str, name: str, role_kind: str, role: str, subjects: list[dict[str, Any]],
             namespace: str | None = None) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": name, "labels": {"app.kubernetes.io/part-of": "sre-core"}}
    if namespace:
        meta["namespace"] = namespace
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": kind, "metadata": meta,
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": role_kind, "name": role}, "subjects": subjects}


def _strip_run_as_user(spec: dict[str, Any]) -> None:
    for holder in [spec, *(spec.get("containers") or []), *(spec.get("initContainers") or [])]:
        sc = holder.get("securityContext")
        if isinstance(sc, dict):
            sc.pop("runAsUser", None)
            sc.pop("runAsGroup", None)
            sc.pop("fsGroup", None)
            if holder is spec:
                sc.setdefault("runAsNonRoot", True)
                sc.setdefault("seccompProfile", {"type": "RuntimeDefault"})


def remediation(docs: list[dict[str, Any]], *, namespace: str, release: str, gateway_namespace: str,
                supervisor_labels: dict[str, str], namespaces: list[str] | None = None) -> list[dict[str, Any]]:
    """Upstream's remediation server, fixed for OpenShift and optionally narrowed to `namespaces`."""
    out: list[dict[str, Any]] = []
    cluster_role = None
    sa_name = None
    for d in docs:
        kind = d.get("kind")
        if kind == "NetworkPolicy":
            continue                                  # replaced below
        if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
            _strip_run_as_user(d["spec"]["template"]["spec"])
        if kind == "ServiceAccount":
            sa_name = d["metadata"]["name"]
        if kind == "ClusterRole":
            cluster_role = d
            if namespaces:
                continue
        if kind == "ClusterRoleBinding" and namespaces:
            continue
        if kind not in ("ClusterRole", "ClusterRoleBinding"):
            d.setdefault("metadata", {})["namespace"] = namespace
        out.append(d)
    if cluster_role is None or sa_name is None:
        raise ValueError("upstream's chart rendered no remediation ServiceAccount or ClusterRole")
    if namespaces:
        rules = []
        for r in cluster_role.get("rules") or []:
            kept = [x for x in r.get("resources") or [] if x.split("/")[0] not in CLUSTER_SCOPED]
            if kept:
                rules.append({**r, "resources": kept})
        subject = [{"kind": "ServiceAccount", "name": sa_name, "namespace": namespace}]
        for ns in namespaces:
            role_name = f"{release}-remediation"
            out.append({"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
                        "metadata": {"name": role_name, "namespace": ns,
                                     "labels": {"app.kubernetes.io/part-of": "sre-core"}}, "rules": rules})
            out.append(_binding("RoleBinding", role_name, "Role", role_name, subject, ns))
    deployment = next((d for d in out if d.get("kind") == "Deployment"), None)
    if deployment is None:
        raise ValueError("upstream's chart rendered no remediation Deployment")
    pod_labels = deployment["spec"]["template"]["metadata"].get("labels") or {}
    out.append({"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                "metadata": {"name": f"{release}-remediation-from-sandboxes", "namespace": namespace,
                             "labels": {"app.kubernetes.io/part-of": "sre-core"}},
                "spec": {"podSelector": {"matchLabels": pod_labels}, "policyTypes": ["Ingress"],
                         "ingress": [{"from": [{"namespaceSelector": {"matchLabels": {
                             "kubernetes.io/metadata.name": gateway_namespace}},
                                                "podSelector": {"matchLabels": dict(supervisor_labels)}}],
                                      "ports": [{"protocol": "TCP", "port": 8000}]}]}})
    return out
