"""Ansible filters over the sre-core library: one renderer for install, lint and evals.

    {{ sre_pack_file | sre_pack }}                         the validated pack (a dict)
    {{ sre_pack_file | sre_render }}                       {relative path: text} of every rendered file
    {{ sre_pack_file | sre_gate_sha }}                     the eval gate checksum
    {{ sre_pack_file | sre_eval_ok(last_result_text) }}    {"ok": bool, "why": str}

The core's directory comes from the environment (SRE_CORE_DIR) or sits two levels above this collection."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _core():
    base = Path(os.environ.get("SRE_CORE_DIR") or Path(__file__).resolve().parents[5])
    if str(base) not in sys.path:
        sys.path.insert(0, str(base))
    from sre_core import pack, render  # noqa: PLC0415
    return pack, render


def _thaw(v):
    if hasattr(v, "items"):
        return {k: _thaw(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_thaw(x) for x in v]
    return v


def sre_pack(path):
    pack, _ = _core()
    return _thaw(pack.load(path))


def sre_render(path):
    pack, render = _core()
    return render.render(pack.load(path), Path(path).parent)


def sre_gate_sha(path):
    pack, render = _core()
    return render.gate_sha(pack.load(path), Path(path).parent)


def sre_eval_ok(path, last_text):
    pack, render = _core()
    try:
        last = json.loads(last_text) if last_text else None
    except ValueError:
        last = None
    ok, why = render.eval_ok(pack.load(path), Path(path).parent, last)
    return {"ok": ok, "why": why}


def sre_toolset_env(path):
    """The environment variables HolmesGPT's data sources read credentials from (holmes.config, sandbox.egress)."""
    pack, _ = _core()
    return pack.toolset_env(pack.load(path))


def sre_cluster_names(path):
    """Object names of a cluster install, openshift or kubernetes (render.cluster_names)."""
    pack, render = _core()
    return render.cluster_names(pack.load(path))


def sre_cluster_manifests(path, image, gateway_ip, core_dir="/opt/sre-core"):
    """{file: YAML} of the bridge, observer, RBAC and config for install.target openshift or kubernetes."""
    pack, render = _core()
    return render.cluster_manifests(pack.load(path), Path(path).parent, image, gateway_ip, core_dir)


def sre_upstream_reader(text, path):
    """Upstream's Holmes ClusterRole (helm template output) bound to the install's read-only account, as YAML."""
    pack, render = _core()
    from sre_core import upstream  # noqa: PLC0415
    p = pack.load(path)
    n = render.cluster_names(p)
    return upstream.dump_all(upstream.reader(upstream.load_all(text), name=n["cluster_reader"], namespace=n["namespace"],
                                             service_account=n["holmes_reader"], alertmanager_role=n["alertmanager_read"],
                                             monitoring_view=pack.install_target(p) == "openshift"))


def sre_upstream_remediation(text, path):
    """Upstream's remediation server (helm template output), fixed for OpenShift and narrowed per the pack, as YAML."""
    pack, _ = _core()
    from sre_core import upstream  # noqa: PLC0415
    p = pack.load(path)
    rem = pack.remediation(p)
    osh = p["integrations"]["openshell"]
    labels = dict(osh.get("supervisor_labels") or {"openshell.ai/boundary-role": "supervisor"})
    return upstream.dump_all(upstream.remediation(upstream.load_all(text), namespace=rem["namespace"], release=rem["release"],
                                                  gateway_namespace=osh["service"]["namespace"],
                                                  supervisor_labels=labels, namespaces=rem["namespaces"] or None))


def sre_remediation(path):
    """The remediation server's facts, or None when the pack does not enable it."""
    pack, _ = _core()
    return pack.remediation(pack.load(path))


def sre_bridge_facts(path):
    """The bridge's install facts: GitHub issues on or off and the App's files, and the liveness probe command."""
    pack, _ = _core()
    p = pack.load(path)
    return {"github": pack.github_enabled(p), "github_files": dict(pack.GITHUB_SECRET_FILES),
            "liveness": pack.heartbeat_probe(p)}


def sre_secret_data(values):
    """A Secret's data: each value base64-encoded. oc apply reports stringData as changed on every run (the server
    never stores it), so a re-run would restart the workloads; data compares equal."""
    import base64
    return {k: base64.b64encode(str(v).encode()).decode() for k, v in (values or {}).items()}


class FilterModule:
    def filters(self):
        return {"sre_pack": sre_pack, "sre_render": sre_render, "sre_gate_sha": sre_gate_sha, "sre_eval_ok": sre_eval_ok,
                "sre_toolset_env": sre_toolset_env, "sre_secret_data": sre_secret_data, "sre_cluster_names": sre_cluster_names,
                "sre_cluster_manifests": sre_cluster_manifests, "sre_upstream_reader": sre_upstream_reader,
                "sre_upstream_remediation": sre_upstream_remediation, "sre_remediation": sre_remediation,
                "sre_bridge_facts": sre_bridge_facts}
