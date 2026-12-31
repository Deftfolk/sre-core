"""install.target openshift: the pack fields, the rendered policy and config, the cluster manifests, upstream's chart
output adapted for OpenShift, the sandbox start script's real credentials, and the bridge's operating settings."""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from sre_core import pack, render, upstream

ROOT = Path(__file__).resolve().parents[1]
OCP = ROOT / "tests" / "fixtures" / "openshift-v3"
IMAGE = "ghcr.io/example/sre-core@sha256:" + "a" * 64


def _d():
    return json.loads((OCP / "pack.json").read_text())


def _write(tmp_path, d):
    import shutil
    shutil.copytree(OCP, tmp_path / "p")
    (tmp_path / "p" / "pack.json").write_text(json.dumps(d))
    return pack.load(tmp_path / "p" / "pack.json"), tmp_path / "p"


def test_the_openshift_fixture_is_valid_and_its_facts_are_derived():
    d = _d()
    assert pack.validate(d) == [] and pack.install_target(d) == "openshift"
    rem = pack.remediation(d)
    assert rem["url"] == "http://shop-sre-remediation-k8s-remediation-mcp-server.shop-sre.svc.cluster.local:8000/mcp"
    assert pack.toolset_env(d) == ["SRE_TOOLSET_REMEDIATION"]
    assert pack.secret_env(d) == {"SRE_SECRET_HOLMES_READER": "holmes-reader-token"}


@pytest.mark.parametrize("change, problem", [
    (lambda d: d["install"].pop("namespace"), "install: missing namespace"),
    (lambda d: d["install"].update(target="k8s"), "install.target: podman"),
    (lambda d: d["integrations"]["observer"].pop("url"), "integrations.observer.url: required on openshift"),
    (lambda d: d["integrations"]["openshell"].update(mode="bundled"), "mode: external on openshift"),
    (lambda d: d["integrations"]["openshell"].pop("oidc"), "integrations.openshell: missing oidc"),
    (lambda d: d["integrations"]["openshell"].pop("ca_file"), "integrations.openshell: missing ca_file"),
    (lambda d: d["integrations"]["remediation"].update(namespaces=[]), "remediation.namespaces"),
    (lambda d: d["holmes"]["secret_env"].clear(), "SRE_SECRET_HOLMES_READER is not declared"),
    (lambda d: d["holmes"]["kubeconfig"].update(token_env="SRE_SECRET_OTHER"), "kubeconfig.token_env"),
    (lambda d: d["integrations"]["alertmanager"].update(token_env="SRE_SECRET_OTHER"), "alertmanager.token_env"),
    (lambda d: d["sandbox"]["egress"][0].update(credential={"env": "SRE_TOOLSET_K", "auth_style": "bearer",
                                                              "header_name": "authorization"}), "tls passthrough is a raw tunnel"),
    (lambda d: d["sandbox"]["egress"][0].update(rules=[{"method": "GET", "path": "/**"}]), "tls passthrough is a raw tunnel"),
    (lambda d: d["sandbox"]["egress"][0].update(tls="skip"), "tls: passthrough"),
    (lambda d: d["sandbox"]["egress"][0].update(allowed_ips=["10.0.0.0/33"]), "allowed_ips"),
    (lambda d: d["settings"].update(loop_seconds=1), "settings.loop_seconds"),
    (lambda d: d["settings"].update(retry=1), "settings: unknown retry"),
    (lambda d: d["holmes"].update(otel={"endpoint": "collector:4317"}), "holmes.otel.endpoint"),
    (lambda d: d["holmes"]["sandbox"].update(cpu="two"), "holmes.sandbox.cpu"),
])
def test_an_invalid_openshift_pack_is_refused_and_says_why(change, problem):
    d = _d()
    change(d)
    assert any(problem in x for x in pack.validate(d)), pack.validate(d)


def test_remediation_is_refused_on_a_podman_product():
    d = json.loads((ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json").read_text())
    d["integrations"]["remediation"] = {"enabled": True}
    assert any("only on a cluster" in x for x in pack.validate(d))


def test_private_ca_hosts_are_raw_tunnels_for_their_binaries_and_the_metrics_policy_is_omitted(tmp_path):
    p, pd = _write(tmp_path, _d())
    out = render.render(p, pd)
    pol = yaml.safe_load(out["openshell/holmes-policy.yaml"])["network_policies"]
    assert "sre-metrics" not in pol                              # every metrics host is a passthrough entry
    kube = pol["sre-egress-0"]
    assert kube["endpoints"] == [{"host": "kubernetes.default.svc.cluster.local", "port": 443, "tls": "skip",
                                  "allowed_ips": ["172.30.0.0/16"]}]
    assert kube["binaries"] == [{"path": "/usr/local/bin/kubectl"}]
    assert "credentials" not in out["openshell/holmes-policy.yaml"]
    d = _d()
    d["sandbox"]["egress"] = d["sandbox"]["egress"][:1]           # Thanos and Alertmanager no longer passthrough
    p, pd = _write(tmp_path / "b", d)
    pol = yaml.safe_load(render.render(p, pd)["openshell/holmes-policy.yaml"])["network_policies"]
    hosts = [e["host"] for e in pol["sre-metrics"]["endpoints"]]
    assert "thanos-querier.openshift-monitoring.svc.cluster.local" in hosts


def test_holmes_gets_upstream_toolset_config_with_real_values_by_reference_and_the_remediation_server(tmp_path):
    p, pd = _write(tmp_path, _d())
    out = render.render(p, pd)
    cfg = yaml.safe_load(out["holmes/config.yaml"])
    prom = cfg["toolsets"]["prometheus/metrics"]["config"]
    assert prom["additional_headers"] == {"Authorization": "Bearer {{ env.SRE_SECRET_HOLMES_READER }}"}
    rem = cfg["mcp_servers"]["kubernetes_remediation"]
    assert rem["approval_required_tools"] == ["run_kubectl_command"]
    assert rem["config"]["extra_headers"] == {"Authorization": "Bearer {{ env.SRE_TOOLSET_REMEDIATION }}"}
    prof = yaml.safe_load(out["openshell/profile-toolsets.yaml"])
    assert prof["credentials"][0]["env_vars"] == ["SRE_TOOLSET_REMEDIATION"]
    assert prof["endpoints"][0]["host"] == "shop-sre-remediation-k8s-remediation-mcp-server.shop-sre.svc.cluster.local"
    ops = yaml.safe_load(out["openshell/profile-ops.yaml"])
    assert ops["endpoints"][0]["host"] == "shop-sre-observer.shop-sre.svc.cluster.local"
    assert all("holmes-reader" not in v and "SRE_SECRET_HOLMES_READER=" not in v for v in out.values())
    d = _d()                                                  # a pack's own entry wins
    d["holmes"]["config"]["mcp_servers"] = {"kubernetes_remediation": {"config": {"url": "http://mine:8000/mcp"}}}
    p, pd = _write(tmp_path / "own", d)
    cfg = yaml.safe_load(render.render(p, pd)["holmes/config.yaml"])
    assert cfg["mcp_servers"]["kubernetes_remediation"] == {"config": {"url": "http://mine:8000/mcp"}}


def test_otel_export_gets_a_tcp_egress_entry(tmp_path):
    d = _d()
    d["holmes"]["otel"] = {"endpoint": "http://otel-collector.observability.svc.cluster.local:4317"}
    p, pd = _write(tmp_path, d)
    pol = yaml.safe_load(render.render(p, pd)["openshell/holmes-policy.yaml"])["network_policies"]
    assert pol["sre-otel"]["endpoints"] == [{"host": "otel-collector.observability.svc.cluster.local", "port": 4317,
                                             "protocol": "tcp"}]


def _manifests(tmp_path, d=None):
    p, pd = _write(tmp_path, d or _d())
    out = render.cluster_manifests(p, pd, IMAGE, "172.30.95.71")
    return {k: list(yaml.safe_load_all(v)) for k, v in out.items()}, p, pd


def test_the_cluster_manifests_are_restricted_v2_and_hold_no_secret_value(tmp_path):
    docs, p, pd = _manifests(tmp_path)
    allv = [d for ds in docs.values() for d in ds]
    assert "runAsUser" not in json.dumps(allv)
    for dep in (d for d in allv if d["kind"] == "Deployment"):
        spec = dep["spec"]["template"]["spec"]
        assert spec["securityContext"] == {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
        for c in spec["containers"] + spec.get("initContainers", []):
            sc = c["securityContext"]
            assert sc["allowPrivilegeEscalation"] is False and sc["capabilities"] == {"drop": ["ALL"]}
            assert sc["readOnlyRootFilesystem"] is True and c["image"] == IMAGE
            assert c["resources"]["requests"]["cpu"] and c["resources"]["limits"]["memory"]
    secrets = [d for d in allv if d["kind"] == "Secret"]
    assert [s["type"] for s in secrets] == ["kubernetes.io/service-account-token"]
    assert all("data" not in s and "stringData" not in s for s in secrets)
    assert render.cluster_manifests(p, pd, IMAGE, "172.30.95.71") == render.cluster_manifests(p, pd, IMAGE, "172.30.95.71")


def test_the_bridge_reaches_holmes_through_the_gateway_service_and_reads_the_kill_switch(tmp_path):
    docs, _, _ = _manifests(tmp_path)
    bridge = next(d for d in docs["30-workloads.yaml"] if d["kind"] == "Deployment" and d["metadata"]["name"] == "shop-sre-bridge")
    spec = bridge["spec"]["template"]["spec"]
    assert spec["hostAliases"] == [{"ip": "172.30.95.71", "hostnames": ["sre--holmesgpt--api.openshell.localhost"]}]
    env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
    assert env["HOLMES_URL"] == "https://sre--holmesgpt--api.openshell.localhost:8080"
    assert env["MATTERMOST_URL"] == "http://mattermost.chat.svc.cluster.local:8065"
    assert bridge["spec"]["strategy"] == {"type": "Recreate"}
    sources = next(v for v in spec["volumes"] if v["name"] == "config")["projected"]["sources"]
    assert sources[1]["configMap"] == {"name": "shop-sre-kill-switch", "optional": True,
                                       "items": [{"key": "disabled", "path": "disabled"}]}
    cm = next(d for d in docs["20-config.yaml"] if d["metadata"]["name"] == "shop-sre-pack")
    assert "pack.json" in cm["data"] and "holmes__config.yaml" in cm["data"]


def test_manifests_refuse_a_floating_image_or_a_podman_pack(tmp_path):
    p, pd = _write(tmp_path, _d())
    with pytest.raises(render.RenderError):
        render.cluster_manifests(p, pd, "ghcr.io/example/sre-core:latest", "172.30.95.71")
    v2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"
    with pytest.raises(render.RenderError):
        render.cluster_manifests(pack.load(v2 / "pack.json"), v2, IMAGE, "172.30.95.71")


def test_resources_and_storage_come_from_the_pack(tmp_path):
    d = _d()
    d["install"].update(storage_size="5Gi", storage_class="gp3-csi", resources={"bridge": {"cpu": "200m", "memory": "512Mi"}})
    docs, _, _ = _manifests(tmp_path, d)
    w = docs["30-workloads.yaml"]
    pvc = next(x for x in w if x["kind"] == "PersistentVolumeClaim")["spec"]
    assert pvc["resources"]["requests"]["storage"] == "5Gi" and pvc["storageClassName"] == "gp3-csi"
    bridge = next(x for x in w if x["kind"] == "Deployment" and x["metadata"]["name"].endswith("bridge"))
    assert bridge["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"] == {"cpu": "200m", "memory": "512Mi"}


CHART_READER = """
apiVersion: v1
kind: ServiceAccount
metadata: {name: x-holmes-service-account}
---
kind: ClusterRole
apiVersion: rbac.authorization.k8s.io/v1
metadata: {name: x-holmes-cluster-role}
rules:
  - {apiGroups: [""], resources: [pods, pods/log], verbs: [get, list]}
  - {apiGroups: [""], resources: [secrets], verbs: [get]}
  - {apiGroups: [external-secrets.io], resources: [externalsecrets], verbs: [get]}
---
kind: ClusterRoleBinding
apiVersion: rbac.authorization.k8s.io/v1
metadata: {name: x-holmes-cluster-role-binding}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: x-holmes-cluster-role}
subjects: [{kind: ServiceAccount, name: x-holmes-service-account, namespace: ns}]
"""

CHART_REMEDIATION = """
apiVersion: v1
kind: ServiceAccount
metadata: {name: k8s-remediation-mcp-sa}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: r-k8s-remediation-mcp-role}
rules:
  - {apiGroups: [apps], resources: [deployments, deployments/scale], verbs: [get, patch]}
  - {apiGroups: [""], resources: [nodes], verbs: [patch]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: r-k8s-remediation-mcp}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: r-k8s-remediation-mcp-role}
subjects: [{kind: ServiceAccount, name: k8s-remediation-mcp-sa, namespace: ns}]
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: r-k8s-remediation-mcp-server}
spec:
  template:
    metadata: {labels: {app: r-k8s-remediation-mcp}}
    spec:
      containers:
        - name: k8s-remediation-mcp
          securityContext: {runAsUser: 1000, runAsNonRoot: true, readOnlyRootFilesystem: true}
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: upstream-policy}
spec: {podSelector: {}}
"""


def test_upstream_reader_role_loses_only_the_secrets_rule_and_binds_the_installs_account():
    out = upstream.reader(upstream.load_all(CHART_READER), name="ns-p-holmes-reader", namespace="ns",
                          service_account="p-holmes-reader", alertmanager_role="ns-p-alertmanager-read")
    role = out[0]
    assert role["metadata"]["name"] == "ns-p-holmes-reader"
    assert [r["resources"] for r in role["rules"]] == [["pods", "pods/log"], ["externalsecrets"]]
    refs = {(b["metadata"]["name"], b["roleRef"]["name"]) for b in out[1:]}
    assert refs == {("ns-p-holmes-reader", "ns-p-holmes-reader"), ("ns-p-holmes-reader-monitoring", "cluster-monitoring-view"),
                    ("ns-p-holmes-reader-alertmanager", "ns-p-alertmanager-read")}
    assert all(b["subjects"] == [{"kind": "ServiceAccount", "name": "p-holmes-reader", "namespace": "ns"}] for b in out[1:])
    assert not any(d["kind"] == "ServiceAccount" for d in out)


def test_upstream_remediation_runs_on_restricted_v2_admits_only_supervisors_and_narrows_to_namespaces():
    docs = upstream.remediation(upstream.load_all(CHART_REMEDIATION), namespace="ns", release="r",
                                gateway_namespace="openshell", supervisor_labels={"openshell.ai/boundary-role": "supervisor"},
                                namespaces=["shop", "web"])
    kinds = [(d["kind"], d["metadata"].get("namespace")) for d in docs]
    assert ("ClusterRole", None) not in kinds and ("ClusterRoleBinding", None) not in kinds
    assert [k for k in kinds if k[0] == "Role"] == [("Role", "shop"), ("Role", "web")]
    role = next(d for d in docs if d["kind"] == "Role")
    assert role["rules"] == [{"apiGroups": ["apps"], "resources": ["deployments", "deployments/scale"], "verbs": ["get", "patch"]}]
    dep = next(d for d in docs if d["kind"] == "Deployment")
    assert "runAsUser" not in json.dumps(dep)
    nps = [d for d in docs if d["kind"] == "NetworkPolicy"]
    assert len(nps) == 1 and nps[0]["metadata"]["name"] == "r-remediation-from-sandboxes"
    peer = nps[0]["spec"]["ingress"][0]["from"][0]
    assert peer["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": "openshell"}
    assert peer["podSelector"]["matchLabels"] == {"openshell.ai/boundary-role": "supervisor"}
    wide = upstream.remediation(upstream.load_all(CHART_REMEDIATION), namespace="ns", release="r",
                                gateway_namespace="openshell", supervisor_labels={"a": "b"})
    assert {d["kind"] for d in wide} >= {"ClusterRole", "ClusterRoleBinding"}       # upstream's default: cluster-wide


def test_the_start_script_writes_a_kubeconfig_a_bundle_and_a_bearer_header_from_secret_env(tmp_path):
    script = (ROOT / "templates" / "openshell" / "holmes-start.sh").read_text()
    c, s = tmp_path / "c", tmp_path / "s"
    (c / "holmes").mkdir(parents=True)
    (c / "trust").mkdir()
    (c / "holmes" / "config.yaml").write_text("x")
    (c / "trust" / "cluster-ca.crt").write_text("CLUSTER-CA\n")
    (c / ".uploaded").write_text("")
    (tmp_path / "sys.pem").write_text("SANDBOX-CA\n")
    for a, b in ((f"C=/sandbox/sre-agent", f"C={c}"), ("S=/tmp/sre-secrets", f"S={s}"), ("/tmp/.kube", str(tmp_path / "kube")),
                 ("/tmp/sre-ca-bundle.pem", str(tmp_path / "bundle.pem")), ("/tmp/.holmes", str(tmp_path / "h")),
                 ("cd /app\nexec python -u server.py", "exit 0")):
        script = script.replace(a, b)
    env = {"PATH": os.environ["PATH"], "OBSERVER_TOKEN": "placeholder", "SSL_CERT_FILE": str(tmp_path / "sys.pem"),
           "SRE_KUBE_SERVER": "https://kubernetes.default.svc.cluster.local:443", "SRE_KUBE_TOKEN_ENV": "SRE_SECRET_R",
           "SRE_SECRET_R": "real-token", "SRE_ALERTMANAGER_TOKEN_ENV": "SRE_SECRET_R"}
    subprocess.run(["sh", "-c", script], env=env, check=True)
    assert (tmp_path / "bundle.pem").read_text() == "SANDBOX-CA\n\nCLUSTER-CA\n\n"     # the sandbox's CA first
    kc = yaml.safe_load((tmp_path / "kube" / "config").read_text())
    assert kc["users"][0]["user"]["token"] == "real-token"
    assert kc["clusters"][0]["cluster"]["certificate-authority"] == str(tmp_path / "bundle.pem")
    assert (s / "alertmanager" / "header").read_text() == "Authorization: Bearer real-token"
    assert oct((tmp_path / "kube" / "config").stat().st_mode & 0o777) == "0o600"
    env["SRE_KUBE_TOKEN_ENV"] = "PATH"                                 # only an SRE_SECRET_* name is read
    subprocess.run(["sh", "-c", script], env=env, check=True)
    assert yaml.safe_load((tmp_path / "kube" / "config").read_text())["users"][0]["user"]["token"] == ""


def test_operating_settings_come_from_the_pack_with_environment_overrides(monkeypatch):
    d = _d()
    assert pack.setting(d, "loop_seconds") == 60 and pack.setting(d, "holmes_timeout_seconds") == 600
    assert pack.setting(d, "investigation_attempts") == 3                        # the default
    monkeypatch.setenv("OPS_LOOP_SECONDS", "90")
    assert pack.setting(d, "loop_seconds") == 90
    assert pack.setting({}, "retry_minutes") == 10


def test_the_sandbox_sizing_and_name_come_from_the_pack(tmp_path):
    d = copy.deepcopy(_d())
    d["holmes"]["sandbox"]["name"] = "investigator"
    d["integrations"]["openshell"]["workspace"] = "ops"
    p, _ = _write(tmp_path, d)
    assert render.holmes_host(p) == "ops--investigator--api.openshell.localhost:8080"
    tasks = (ROOT / "ansible_collections/deftfolk/sre_core/roles/install/tasks/openshell_sandbox.yml").read_text()
    assert "sbx.cpu | default('500m' if sre_on_cluster else '2')" in tasks
    assert "{% for k, v in s.env.items() if v | string | length > 0 %}" in tasks        # unset options stay unset


def test_the_running_bridge_and_observer_load_a_pack_alone():
    # live (2026-12-27): on OpenShift their ConfigMap holds only pack.json, and loading it demanded the skills,
    # eval cases and model list next to it, so both pods crash-looped
    import json, tempfile
    from pathlib import Path
    from sre_core import pack
    d = json.loads((Path(__file__).parent / "fixtures" / "openshift-v3" / "pack.json").read_text())
    with tempfile.TemporaryDirectory() as t:
        f = Path(t) / "pack.json"
        f.write_text(json.dumps(d))
        assert pack.load(f, files=False)["id"] == d["id"]
        try:
            pack.load(f)
            raise AssertionError("files=True must still check the named files")
        except pack.PackError:
            pass


def test_the_bridge_bundle_keeps_a_newline_between_files_and_conversations_follow_the_settings():
    # live (2026-12-27): the joined bundle broke on a file without a trailing newline (Alertmanager unverifiable);
    # a test bridge on a shared bot answered DMs because conversations were always on
    import json
    from pathlib import Path
    from sre_core import pack, render
    f = Path(__file__).parent / "fixtures" / "openshift-v3" / "pack.json"
    d = json.loads(f.read_text())
    m = render.cluster_manifests(pack.load(f), f.parent, "registry.example/sre-core@sha256:" + "0" * 64, "10.0.0.1")
    text = json.dumps(m)
    assert "do cat" in text and "done > /etc/sre-ca/ca-bundle.pem" in text
    import yaml
    envs = [e for doc in yaml.safe_load_all(m["30-workloads.yaml"]) if doc and doc["kind"] == "Deployment"
            for c in doc["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])]
    assert {"name": "CHATOPS_CONVERSATIONS", "value": "1"} in envs
    d.setdefault("settings", {})["conversations"] = 0
    assert pack.validate(d) == []


def test_the_gateway_ca_file_is_built_from_the_cluster_only_when_missing(tmp_path):
    import os, subprocess, yaml, jinja2
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    tasks = yaml.safe_load((root / "ansible_collections/deftfolk/sre_core/roles/install/tasks/cluster.yml").read_text())
    task = next(t for t in tasks if t.get("name", "").startswith("The gateway's CA file"))
    env_ = jinja2.Environment()
    env_.filters["quote"] = str                                  # Ansible's shell-quote filter; these words need none
    cmd = env_.from_string(task["ansible.builtin.shell"]["cmd"]).render(
        sre_secrets_dir=str(tmp_path), sre_gw={"ca_file": "gw-ca.crt", "service": {"namespace": "openshell"}},
        sre_kube=["oc"], sre_ocp=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "oc").write_text('#!/bin/sh\ncase "$*" in *secret*) printf "R1dDQQ==";; *) printf "INGRESS";; esac\n')
    (bin_ / "oc").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env=env)
    f = tmp_path / "gw-ca.crt"
    assert out.returncode == 0 and "BUILT" in out.stdout and f.read_text() == "GWCA\nINGRESS\n"
    assert oct(f.stat().st_mode & 0o777) == "0o600"
    f.write_text("MINE\n")
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env=env)
    assert out.returncode == 0 and "BUILT" not in out.stdout and f.read_text() == "MINE\n"


def test_openshell_monitoring_is_opt_in_and_each_rule_queries_only_its_own_namespace():
    import json, re, yaml
    from pathlib import Path
    from sre_core import pack, render
    root = Path(__file__).resolve().parents[1]
    f = root / "tests" / "fixtures" / "openshift-v3" / "pack.json"
    d = json.loads(f.read_text())
    img = "r@sha256:" + "0" * 64
    assert "40-openshell-monitoring.yaml" not in render.cluster_manifests(pack._freeze(d), f.parent, img, "10.0.0.1")
    d["integrations"]["openshell"]["monitor"] = True
    assert any("needs integrations.openshell.service.labels" in x for x in pack.validate(d))
    d["integrations"]["openshell"]["service"]["labels"] = {"app": "openshell"}
    assert pack.validate(d) == []
    m = render.cluster_manifests(pack._freeze(d), f.parent, img, "10.0.0.1")
    docs = [x for x in yaml.safe_load_all(m["40-openshell-monitoring.yaml"]) if x]
    mons = {x["metadata"]["namespace"]: x for x in docs if x["kind"] == "ServiceMonitor"}
    assert mons["openshell"]["spec"]["selector"]["matchLabels"] == {"app": "openshell"}
    assert mons["openshell"]["spec"]["endpoints"][0]["port"] == "metrics"
    skills = {p.name for p in (root / "skills").iterdir() if p.is_dir()}
    names = set()
    for rule_doc in (x for x in docs if x["kind"] == "PrometheusRule"):
        ns = rule_doc["metadata"]["namespace"]
        for r in rule_doc["spec"]["groups"][0]["rules"]:
            names.add(r["alert"])
            assert set(re.findall(r'namespace="([^"]+)"', r["expr"])) == {ns}, r["alert"]   # user-workload scoping
            assert r["labels"]["component"] == "openshell" and r["annotations"]["skill"] in skills, r["alert"]
    assert {"OpenShellComponentDown", "SandboxPodCrashLooping", "OpenShellVolumeFilling", "OpenShellRelayRejections",
            "OpenShellSupervisorSessionsLost", "SandboxNotReady"} <= names


def test_alert_windows_come_from_settings_by_severity():
    import json, yaml
    from pathlib import Path
    from sre_core import pack, render
    f = Path(__file__).parent / "fixtures" / "openshift-v3" / "pack.json"
    d = json.loads(f.read_text())
    d["integrations"]["openshell"]["monitor"] = True
    d["integrations"]["openshell"]["service"]["labels"] = {"app.kubernetes.io/name": "openshell"}
    d.setdefault("settings", {}).update(alert_for_minutes_critical=1, alert_for_minutes_warning=7, alert_for_minutes_sustained=30)
    p = pack._freeze(d)
    rules = [r for text in render.cluster_manifests(p, f.parent, "r@sha256:" + "0" * 64, "10.0.0.1").values()
             for doc in yaml.safe_load_all(text) if doc and doc.get("kind") == "PrometheusRule"
             for g in doc["spec"]["groups"] for r in g["rules"]]
    assert rules
    for r in rules:
        want = {"critical": "1m", "warning": "7m"}[r["labels"]["severity"]]
        assert r["for"] in (want, "30m"), r


def test_the_bridge_serves_incident_memory_on_its_service_with_the_observer_token(tmp_path):
    docs, p, _ = _manifests(tmp_path)
    bridge = next(d for d in docs["30-workloads.yaml"] if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-bridge"))
    spec = bridge["spec"]["template"]["spec"]
    c = spec["containers"][0]
    assert {"name": "observer-token", "mountPath": "/etc/sre-observer", "readOnly": True} in c["volumeMounts"]
    assert {"name": "SRE_HISTORY_TOKEN_FILE", "value": "/etc/sre-observer/token"} in c["env"]
    vol = next(v for v in spec["volumes"] if v["name"] == "observer-token")
    assert vol["secret"]["secretName"].endswith("-observer-token")
    names = render.cluster_names(p)
    assert render.values(p)["BRIDGE_URL"] == f"http://{names['bridge']}.{names['namespace']}.svc.cluster.local:9110"


def test_the_cluster_bridge_mounts_the_github_app_only_when_issues_are_on_and_probes_its_heartbeat(tmp_path):
    d = _d()
    d["integrations"]["github"] = {"enabled": True}
    docs, p, _ = _manifests(tmp_path, d)
    bridge = [x for x in docs["30-workloads.yaml"] if x["kind"] == "Deployment" and x["metadata"]["name"].endswith("-bridge")][0]
    spec = bridge["spec"]["template"]["spec"]
    c = spec["containers"][0]
    assert {"name": "GITHUB_SECRET_DIR", "value": "/run/secrets/github"} in c["env"]
    assert {"name": "github-app", "mountPath": "/run/secrets/github", "readOnly": True} in c["volumeMounts"]
    assert {"name": "github-app", "secret": {"secretName": render.cluster_names(p)["github"]}} in spec["volumes"]
    assert c["livenessProbe"]["exec"]["command"] == pack.heartbeat_probe(p)
    d["integrations"]["github"] = {"enabled": False}
    docs, _, _ = _manifests(tmp_path / "off", d)
    bridge = [x for x in docs["30-workloads.yaml"] if x["kind"] == "Deployment" and x["metadata"]["name"].endswith("-bridge")][0]
    assert not any(v["name"] == "github-app" for v in bridge["spec"]["template"]["spec"]["volumes"])
