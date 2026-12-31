"""install.target kubernetes, the k3s cluster in Podman Desktop: the pack fields, and the cluster manifests without
OpenShift's own APIs (service CA operator, ingress CA, cluster-monitoring-view), with the same restricted pods, the same
approval path and the same remediation ceiling as on OpenShift."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from sre_core import pack, render, upstream

ROOT = Path(__file__).resolve().parents[1]
K8S = ROOT / "tests" / "fixtures" / "kubernetes-v3"
COLL = ROOT / "ansible_collections" / "deftfolk" / "sre_core"
IMAGE = "ghcr.io/example/sre-core@sha256:" + "a" * 64


def _d():
    return json.loads((K8S / "pack.json").read_text())


def _manifests(tmp_path, d=None):
    shutil.copytree(K8S, tmp_path / "p")
    (tmp_path / "p" / "pack.json").write_text(json.dumps(d or _d()))
    p = pack.load(tmp_path / "p" / "pack.json")
    out = render.cluster_manifests(p, tmp_path / "p", IMAGE, "10.43.0.20")
    return [doc for v in out.values() for doc in yaml.safe_load_all(v)], p


def test_the_kubernetes_fixture_is_valid_and_remediation_is_wired():
    d = _d()
    assert pack.validate(d) == [] and pack.install_target(d) == "kubernetes" and pack.on_cluster(d)
    assert pack.remediation(d)["url"] == \
        "http://shop-sre-remediation-k8s-remediation-mcp-server.shop-sre.svc.cluster.local:8000/mcp"
    assert any(e["name"] == "remediation" for e in pack.source_endpoints(d))       # the sandbox may reach it


@pytest.mark.parametrize("change, problem", [
    (lambda d: d["integrations"]["openshell"].pop("mtls"), "oidc or mtls on kubernetes"),
    (lambda d: d["integrations"]["openshell"].update(oidc={"issuer": "https://sso.example.com/r", "client_id": "c",
                                                           "secret_file": "s"}), "oidc or mtls on kubernetes"),
    (lambda d: d["integrations"]["openshell"].update(mtls={"secret": "Bad_Name"}), "integrations.openshell.mtls.secret"),
    (lambda d: d["integrations"]["openshell"].update(mtls={"other": "x"}), "integrations.openshell.mtls: unknown other"),
    (lambda d: d["integrations"]["openshell"].update(mode="bundled"), "mode: external on kubernetes"),
    (lambda d: d["integrations"]["observer"].pop("url"), "integrations.observer.url: required on kubernetes"),
    (lambda d: d["install"].update(context="bad context"), "install.context"),
    (lambda d: d["install"].pop("namespace"), "install: missing namespace"),
])
def test_an_invalid_kubernetes_pack_is_refused_and_says_why(change, problem):
    d = _d()
    change(d)
    assert any(problem in x for x in pack.validate(d)), pack.validate(d)


def test_openshift_keeps_oidc_and_has_no_context_or_mtls():
    d = json.loads((ROOT / "tests" / "fixtures" / "openshift-v3" / "pack.json").read_text())
    d["install"]["context"] = "x"
    d["integrations"]["openshell"]["mtls"] = {}
    problems = pack.validate(d)
    assert any("install: unknown context" in x for x in problems)
    assert any("integrations.openshell: unknown mtls" in x for x in problems)


def test_the_manifests_use_no_openshift_api_and_stay_restricted(tmp_path):
    docs, _ = _manifests(tmp_path)
    text = json.dumps(docs)
    assert "openshift" not in text and "cluster-monitoring-view" not in text and "service-ca" not in text
    for dep in (d for d in docs if d["kind"] == "Deployment"):
        spec = dep["spec"]["template"]["spec"]
        assert spec["securityContext"] == {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
        for c in spec["containers"] + spec.get("initContainers", []):
            sc = c["securityContext"]
            assert sc["allowPrivilegeEscalation"] is False and sc["capabilities"] == {"drop": ["ALL"]}
            assert sc["readOnlyRootFilesystem"] is True
    secrets = [d for d in docs if d["kind"] == "Secret"]
    assert [s["type"] for s in secrets] == ["kubernetes.io/service-account-token"]


def test_the_bridge_reaches_holmes_through_the_gateway_and_trusts_only_system_and_gateway_cas(tmp_path):
    docs, _ = _manifests(tmp_path)
    bridge = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "shop-sre-bridge")
    spec = bridge["spec"]["template"]["spec"]
    assert spec["hostAliases"] == [{"ip": "10.43.0.20", "hostnames": ["sre--holmesgpt--api.openshell.localhost"]}]
    env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
    assert env["ALERTMANAGER_URL"] == "http://alertmanager.shop.svc.cluster.local:9093"
    assert env["HOLMES_URL"] == "https://sre--holmesgpt--api.openshell.localhost:8080"
    bundle = spec["initContainers"][0]["command"][-1]
    assert bundle.startswith("for f in /etc/ssl/certs/ca-certificates.crt /etc/sre-openshell/ca.crt; do cat")
    sources = next(v for v in spec["volumes"] if v["name"] == "config")["projected"]["sources"]
    assert sources[1]["configMap"]["name"] == "shop-sre-kill-switch"                  # the kill switch, as on OpenShift
    observer = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "shop-sre-observer")
    assert "SRE_SERVICE_CA" not in json.dumps(observer)


def test_the_reader_skips_cluster_monitoring_view_off_openshift():
    role = [{"kind": "ClusterRole", "metadata": {"name": "x"}, "rules": [
        {"apiGroups": [""], "resources": ["pods", "secrets"], "verbs": ["get"]}]}]
    import copy
    kinds = lambda docs: [(d["kind"], d["roleRef"]["name"]) for d in docs if d["kind"] == "ClusterRoleBinding"]  # noqa: E731
    k8s = upstream.reader(copy.deepcopy(role), name="r", namespace="n", service_account="sa", alertmanager_role="am",
                          monitoring_view=False)
    ocp = upstream.reader(copy.deepcopy(role), name="r", namespace="n", service_account="sa", alertmanager_role="am")
    assert ("ClusterRoleBinding", "cluster-monitoring-view") not in kinds(k8s)
    assert ("ClusterRoleBinding", "cluster-monitoring-view") in kinds(ocp)
    assert k8s[0]["rules"] == []                                         # a rule naming core secrets is dropped


def test_the_install_uses_kubectl_with_the_context_and_logs_in_with_mtls():
    tasks = (COLL / "roles" / "install" / "tasks" / "cluster.yml").read_text()
    assert "['kubectl'] + (['--context', sre_p.install.context]" in tasks
    assert "openshell-client-tls" in tasks and "--local" in tasks and "when: sre_gw.oidc is defined" in tasks
    assert "pod-security.kubernetes.io/enforce=restricted" in tasks
    assert '"openshift={{ sre_ocp | lower }}"' in tasks
    for role in ("install", "test", "down"):
        main = (COLL / "roles" / role / "tasks" / "main.yml").read_text()
        assert "in ['openshift', 'kubernetes']" in main and "cluster.yml" in main


def test_the_gateway_ca_file_on_kubernetes_has_no_ingress_ca(tmp_path):
    import os
    import subprocess
    import jinja2
    tasks = yaml.safe_load((COLL / "roles" / "install" / "tasks" / "cluster.yml").read_text())
    task = next(t for t in tasks if t.get("name", "").startswith("The gateway's CA file"))
    env_ = jinja2.Environment()
    env_.filters["quote"] = lambda x: "'" + str(x).replace("'", "'\\''") + "'"
    cmd = env_.from_string(task["ansible.builtin.shell"]["cmd"]).render(
        sre_secrets_dir=str(tmp_path), sre_gw={"ca_file": "gw-ca.crt", "service": {"namespace": "openshell"}},
        sre_kube=["kubectl", "--context", "shop-k3s"], sre_ocp=False)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "kubectl").write_text('#!/bin/sh\n[ "$1 $2" = "--context shop-k3s" ] || exit 9\n'
                                  'case "$*" in *secret*) printf "R1dDQQ==";; *) exit 7;; esac\n')
    (bin_ / "kubectl").chmod(0o755)
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"})
    assert out.returncode == 0 and "BUILT" in out.stdout, out.stderr
    assert (tmp_path / "gw-ca.crt").read_text() == "GWCA\n\n"
