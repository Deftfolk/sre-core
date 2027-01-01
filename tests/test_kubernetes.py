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


# ── 3.6.2: the alert rules reach the product's Prometheus; the plugin's state comes from ConfigMaps ──────────────

def _by_kind(docs, kind):
    return [d for d in docs if d["kind"] == kind]


@pytest.mark.parametrize("change, problem", [
    (lambda d: d["integrations"]["prometheus"].update(rules={"via": "thanos"}), "{via: operator, labels}"),
    (lambda d: d["integrations"]["prometheus"].update(rules={"via": "configmap", "namespace": "shop"}),
     "integrations.prometheus.rules: missing name"),
    (lambda d: d["integrations"]["prometheus"].update(rules={"via": "operator", "labels": {"release": "a b"}}),
     "integrations.prometheus.rules.labels"),
    (lambda d: d["observer"].update(config_maps=[{"name": "state", "path": "relative"}]), "config_maps[0].path"),
    (lambda d: d["observer"].update(config_maps=[{"name": "state", "path": "/etc/sre-agent"}]), "config_maps[0].path"),
    (lambda d: d["observer"].update(config_maps=[{"name": "a", "path": "/state"}, {"name": "b", "path": "/state"}]),
     "each path once"),
    (lambda d: d["observer"].update(env={"SRE_PACK_FILE": "/x"}), "observer.env"),
])
def test_invalid_rules_or_plugin_state_are_refused(change, problem):
    d = _d()
    change(d)
    assert any(problem in x for x in pack.validate(d)), pack.validate(d)


def test_rules_and_plugin_state_are_cluster_only():
    d = json.loads((ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json").read_text())
    d["integrations"]["prometheus"]["rules"] = {"via": "operator"}
    d["observer"]["config_maps"] = [{"name": "state", "path": "/state"}]
    problems = pack.validate(d)
    assert any("integrations.prometheus.rules: only on openshift or kubernetes" in x for x in problems)
    assert any("observer.config_maps: only on openshift or kubernetes" in x for x in problems)


def test_without_rules_nothing_is_rendered_for_prometheus(tmp_path):
    docs, _ = _manifests(tmp_path)
    assert not _by_kind(docs, "PrometheusRule") and not _by_kind(docs, "ServiceMonitor")


def test_operator_rules_are_prometheus_rules_and_both_parts_are_monitored(tmp_path):
    d = _d()
    d["integrations"]["prometheus"]["rules"] = {"via": "operator", "labels": {"release": "kps"}}
    docs, _ = _manifests(tmp_path, d)
    rules = {r["metadata"]["name"]: r for r in _by_kind(docs, "PrometheusRule")}
    assert set(rules) == {"shop-sre-core", "shop-sre-shop"}                       # the core's and the pack's
    core = rules["shop-sre-core"]
    assert core["metadata"]["namespace"] == "shop-sre" and core["metadata"]["labels"]["release"] == "kps"
    alerts = {r["alert"] for g in core["spec"]["groups"] for r in g["rules"]}
    assert {"SreBridgeStalled", "ObserverDown", "SandboxNotReady"} <= alerts
    assert all("@@" not in r["expr"] for g in core["spec"]["groups"] for r in g["rules"])   # the prefix is filled
    services = {s["metadata"]["name"]: s for s in _by_kind(docs, "Service")}
    for sm in _by_kind(docs, "ServiceMonitor"):                  # each selects a Service that exists, by its labels
        svc = services[sm["metadata"]["name"]]
        assert sm["spec"]["selector"]["matchLabels"].items() <= svc["metadata"]["labels"].items()
        assert sm["spec"]["endpoints"][0]["port"] in {p["name"] for p in svc["spec"]["ports"]}
        assert sm["metadata"]["labels"]["release"] == "kps"
    assert {sm["metadata"]["name"] for sm in _by_kind(docs, "ServiceMonitor")} == {"shop-sre-bridge", "shop-sre-observer"}


def test_configmap_rules_land_in_the_prometheus_namespace_with_the_scrape_targets(tmp_path):
    d = _d()
    d["integrations"]["prometheus"]["rules"] = {"via": "configmap", "namespace": "shop", "name": "sre-core-rules"}
    docs, _ = _manifests(tmp_path, d)
    cm = next(c for c in _by_kind(docs, "ConfigMap") if c["metadata"]["name"] == "sre-core-rules")
    assert cm["metadata"]["namespace"] == "shop" and {"core.json", "shop.json", "scrape-configs"} == set(cm["data"])
    assert "@@" not in cm["data"]["core.json"]
    scrape = yaml.safe_load(cm["data"]["scrape-configs"])["scrape_configs"]
    assert {j["job_name"]: j["static_configs"][0]["targets"] for j in scrape} == {
        "sre-bridge": ["shop-sre-bridge.shop-sre.svc.cluster.local:9110"],
        "sre-observer": ["shop-sre-observer.shop-sre.svc.cluster.local:8080"]}
    assert not _by_kind(docs, "PrometheusRule")


def test_openshift_observer_monitor_now_matches_its_service(tmp_path):
    # 3.2 to 3.6.1: the observer's ServiceMonitor (openshell.monitor) selected app=<observer>, a label its Service lacked
    f = ROOT / "tests" / "fixtures" / "openshift-v3" / "pack.json"
    d = json.loads(f.read_text())
    d["integrations"]["openshell"].update(monitor=True, service={**d["integrations"]["openshell"]["service"],
                                                                 "labels": {"app": "openshell"}})
    d["integrations"]["prometheus"]["rules"] = {"via": "operator"}
    out = render.cluster_manifests(pack._freeze(d), f.parent, IMAGE, "10.0.0.1")
    docs = [x for v in out.values() for x in yaml.safe_load_all(v)]
    obs = next(s for s in _by_kind(docs, "Service") if s["metadata"]["name"] == "shop-sre-observer")
    monitors = [m for m in _by_kind(docs, "ServiceMonitor") if m["metadata"]["name"] == "shop-sre-observer"]
    assert len(monitors) == 1                                      # monitor already covers the observer: no duplicate
    assert monitors[0]["spec"]["selector"]["matchLabels"].items() <= obs["metadata"]["labels"].items()


def test_the_observer_mounts_the_products_state_and_reads_its_settings(tmp_path):
    d = _d()
    d["observer"]["config_maps"] = [{"name": "shop-state", "path": "/var/lib/shop"}]
    d["observer"]["env"] = {"SHOP_DIR": "/var/lib/shop"}
    docs, _ = _manifests(tmp_path, d)
    obs = next(x for x in docs if x["kind"] == "Deployment" and x["metadata"]["name"] == "shop-sre-observer")
    spec = obs["spec"]["template"]["spec"]
    c = spec["containers"][0]
    assert {"name": "SHOP_DIR", "value": "/var/lib/shop"} in c["env"]
    assert {"name": "product-state-0", "mountPath": "/var/lib/shop", "readOnly": True} in c["volumeMounts"]
    assert {"name": "product-state-0", "configMap": {"name": "shop-state", "optional": True}} in spec["volumes"]
