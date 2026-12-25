"""The Ansible collection (docs/PLAN.md D2): syntax, the filter plugin, and the pod's security properties."""

from __future__ import annotations

import importlib.util
import json
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
COLL = ROOT / "ansible_collections" / "deftfolk" / "sre_core"
V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json"
jinja2 = pytest.importorskip("jinja2")
yaml = pytest.importorskip("yaml")


def _filters():
    spec = importlib.util.spec_from_file_location("sre_core_filters", COLL / "plugins" / "filter" / "sre_core.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.FilterModule().filters()


def test_the_filter_plugin_returns_the_cores_pack_and_render():
    f = _filters()
    p = f["sre_pack"](str(V2))
    assert p["id"] == "deftfolk-sre" and isinstance(p["observer"]["pods"], list)
    from sre_core import pack, render
    assert f["sre_render"](str(V2)) == render.render(pack.load(V2), V2.parent)
    assert f["sre_eval_ok"](str(V2), "")["ok"] is False


def _render(name, placement="sandbox", signer="actuator", flow=None, toolset_env=None, ca=None):
    p = _filters()["sre_pack"](str(V2))
    p["holmes"]["placement"], p["actions"]["signer"] = placement, signer
    if flow is not None:
        p["flow"] = flow
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(COLL / "roles" / "install" / "templates")),
                             undefined=jinja2.StrictUndefined)
    env.filters["to_json"] = json.dumps
    from urllib.parse import urlsplit
    env.filters["urlsplit"] = lambda url, part: getattr(urlsplit(url), part)
    return env.get_template(name).render(
        sre_p=p, sre_image="ghcr.io/deftfolk/sre-core@sha256:" + "a" * 64, sre_image_core_dir="/opt/sre-core",
        sre_config_dir="/h/.deftfolk/sre/config", sre_state="/h/.deftfolk/sre", sre_secrets_dir="/h/secrets",
        sre_core_dir="/h/sre-core", sre_python="/usr/bin/python3", sre_actuator_mode="dry-run",
        sre_chat_host_url="http://127.0.0.1:8065", sre_holmes_url="https://sre--holmesgpt--api.openshell.localhost:19705",
        sre_spec_sha="x", sre_images=json.loads((ROOT / "images.json").read_text()),
        sre_sec={"holmes_api_key": "h", "observer_token": "o", "actions_hmac_key": "K", "temporal_db_password": "T"},
        sre_flow_venv="/h/.deftfolk/sre/flow-venv", sre_toolset_env=toolset_env or {},
        sre_osh_ca_bundle=ca or "", sre_osh=json.loads((ROOT / "openshell.json").read_text()),
        sre_ids={"approver_ids": ["a" * 26]}, sre_model_env={"OPENAI_API_BASE": "http://m", "OPENAI_API_KEY": "mk"})


def _containers(placement, signer, flow=None, toolset_env=None):
    pod = yaml.safe_load(_render("pod.yaml.j2", placement, signer, flow, toolset_env))
    return {c["name"]: c for c in pod["spec"]["containers"]}, pod


def test_the_bridge_never_holds_the_signing_key_when_the_actuator_signs():
    cs, _ = _containers("sandbox", "actuator")
    assert "holmes" not in cs and "bridge" in cs                          # HolmesGPT is always its sandbox
    assert "ACTIONS_HMAC_KEY" not in {e["name"] for e in cs["bridge"]["env"]}
    assert "ACTIONS_HMAC_KEY" not in _render("secrets.yaml.j2", "sandbox", "actuator")
    cs, _ = _containers("sandbox", "bridge")
    assert "holmes" not in cs and "ACTIONS_HMAC_KEY" in {e["name"] for e in cs["bridge"]["env"]}
    secrets = _render("secrets.yaml.j2", "sandbox", "actuator")
    assert "OPENAI_API_KEY" not in secrets and "observer-header" not in secrets   # the sandbox's are providers


def test_every_container_is_non_root_read_only_and_ports_bind_loopback():
    cs, pod = _containers("pod", "actuator")
    for c in [*cs.values(), *pod["spec"]["initContainers"]]:
        sc = c["securityContext"]
        assert sc["readOnlyRootFilesystem"] and not sc["allowPrivilegeEscalation"] and "ALL" in sc["capabilities"]["drop"]
    for c in cs.values():
        assert c["securityContext"]["runAsNonRoot"]
        assert all(p.get("hostIP") == "127.0.0.1" for p in c.get("ports", []))
    assert "OPENAI_API_KEY" not in {e["name"] for e in cs["bridge"]["env"]}   # the model key stays with HolmesGPT
    assert {"containerPort": 19704, "hostPort": 19704, "hostIP": "127.0.0.1"} in cs["bridge"]["ports"]  # the slash command


def test_the_launchd_jobs_take_the_products_label_and_run_from_the_core():
    obs = plistlib.loads(_render("observer.plist.j2").encode())
    act = plistlib.loads(_render("actuator.plist.j2").encode())
    assert obs["Label"] == "com.deftfolk.ops-observer" and act["Label"] == "com.deftfolk.sre-actuator"
    assert obs["ProgramArguments"][1:3] == ["-m", "sre_core.observer"] and act["StartInterval"] == 60
    assert obs["EnvironmentVariables"]["PYTHONPATH"] == "/h/sre-core"
    assert "token" not in json.dumps(obs).lower().replace("--token-file", "").replace("observer_token", "")


@pytest.mark.skipif(not shutil.which("ansible-playbook"), reason="ansible not installed")
def test_the_playbooks_pass_ansible_syntax_check():
    for pb in ("install", "down", "test"):
        import os
        out = subprocess.run([shutil.which("ansible-playbook"), "--syntax-check", str(COLL / "playbooks" / f"{pb}.yml")],
                             env={**os.environ, "ANSIBLE_COLLECTIONS_PATH": str(ROOT), "ANSIBLE_LOCALHOST_WARNING": "False"},
                             capture_output=True, text=True, timeout=120)
        assert out.returncode == 0, out.stdout + out.stderr


def test_every_container_has_limits_and_a_liveness_probe_and_bundled_monitoring_is_in_the_pod():
    cs, pod = _containers("pod", "actuator")
    assert {"bridge", "prometheus", "alertmanager"} <= set(cs) and "holmes" not in cs
    for c in cs.values():
        assert c["resources"]["limits"]["memory"] and (c["livenessProbe"].get("httpGet") or c["livenessProbe"]["exec"])
    for name in ("prometheus", "alertmanager"):                 # no curl in these images: Podman's httpGet would always fail
        assert cs[name]["livenessProbe"]["exec"]["command"][0] == "wget"
    assert cs["prometheus"]["image"].split("@")[1].startswith("sha256:")
    assert {"name": "ALERTMANAGER_URL", "value": "http://127.0.0.1:9093"} in cs["bridge"]["env"]
    assert cs["prometheus"]["ports"][0] == {"containerPort": 9090, "hostPort": 19700, "hostIP": "127.0.0.1"}


# ── the Temporal backbone in the pod (T1, #42) ──────────────────────────────────────────────────────────────

FLOW = {"enabled": True, "port": 19707, "ui_port": 19708}


def test_flow_adds_temporal_to_the_pod_hardened_like_every_other_container():
    cs, pod = _containers("pod", "actuator", FLOW)
    assert {"temporal-db", "temporal-setup", "temporal", "temporal-ui"} <= set(cs)
    for c in [*cs.values(), *pod["spec"]["initContainers"]]:
        sc = c["securityContext"]
        assert sc["readOnlyRootFilesystem"] and not sc["allowPrivilegeEscalation"] and "ALL" in sc["capabilities"]["drop"]
    for c in cs.values():
        assert c["securityContext"]["runAsNonRoot"] and c["resources"]["limits"]["memory"] and c["livenessProbe"]
        assert all(p.get("hostIP") == "127.0.0.1" for p in c.get("ports", []))
        assert "@sha256:" in c["image"]
    assert cs["temporal"]["ports"] == [{"containerPort": 7233, "hostPort": 19707, "hostIP": "127.0.0.1"}]
    assert cs["temporal-ui"]["ports"] == [{"containerPort": 8080, "hostPort": 19708, "hostIP": "127.0.0.1"}]
    assert "ports" not in cs["temporal-db"] and "listen_addresses=127.0.0.1" in cs["temporal-db"]["args"]
    env = {e["name"]: e for e in cs["temporal"]["env"]}
    assert env["NUM_HISTORY_SHARDS"]["value"] == "512" and "secretKeyRef" in env["POSTGRES_PWD"]["valueFrom"]
    assert "temporal-db" in pod["spec"]["initContainers"][0]["command"][2]
    for c in cs.values():                                  # nothing in the pod holds the signing key
        assert "ACTIONS_HMAC_KEY" not in {e["name"] for e in c.get("env", [])}
    secrets = list(yaml.safe_load_all(_render("secrets.yaml.j2", "pod", "actuator", FLOW)))
    assert secrets[-1]["stringData"] == {"POSTGRES_PASSWORD": "T"}


def test_without_flow_the_pod_and_secrets_render_exactly_as_before():
    for placement in ("pod", "sandbox"):
        assert _render("pod.yaml.j2", placement) == _render("pod.yaml.j2", placement, flow={"enabled": False, "port": 1})
        cs, _ = _containers(placement, "actuator")
        assert not any(n.startswith("temporal") for n in cs)
    assert "temporal" not in _render("secrets.yaml.j2", "pod")
    ui_off = {**FLOW}
    ui_off.pop("ui_port")
    cs, _ = _containers("pod", "actuator", ui_off)
    assert "temporal" in cs and "temporal-ui" not in cs


def test_the_flow_worker_job_runs_the_worker_from_its_venv_on_temporals_loopback_port():
    w = plistlib.loads(_render("flow-worker.plist.j2", "pod", "actuator", FLOW).encode())
    args = w["ProgramArguments"]
    assert w["Label"] == "com.deftfolk.sre-flow-worker" and w["KeepAlive"] is True
    assert args[:3] == ["/h/.deftfolk/sre/flow-venv/bin/python", "-m", "sre_core.flow.worker"]
    assert args[args.index("--temporal") + 1] == "127.0.0.1:19707" and "--kill-switch" in args
    assert "token" not in json.dumps(w).lower()




def test_toolset_credentials_never_reach_the_agent_pod():
    creds = {"SRE_TOOLSET_LOKI_KEY": "glsa-secret"}                   # they go to the sandbox as provider placeholders
    pod, secrets = _render("pod.yaml.j2", "sandbox", toolset_env=creds), _render("secrets.yaml.j2", "sandbox", toolset_env=creds)
    assert "SRE_TOOLSET_LOKI_KEY" not in pod and "glsa-secret" not in pod and "glsa-secret" not in secrets
    assert pod == _render("pod.yaml.j2", "sandbox", toolset_env={})


# ── the bundled OpenShell platform (O1, #48) ────────────────────────────────────────────────────────────────

def _osh(name):
    p = _filters()["sre_pack"](str(V2))
    p["integrations"]["openshell"] = {"mode": "bundled", "gateway_port": 19870}
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(COLL / "roles" / "install" / "templates")),
                             undefined=jinja2.StrictUndefined)
    return env.get_template(f"openshell/{name}.j2").render(
        sre_p=p, sre_osh=json.loads((ROOT / "openshell.json").read_text()), sre_osh_pod="deftfolk-sre-openshell",
        sre_osh_volume="deftfolk-sre-data-openshell", sre_osh_dir="/h/.deftfolk/sre/openshell",
        sre_config_dir="/h/.deftfolk/sre/config", sre_osh_spec_sha="x")


def test_the_openshell_pod_is_one_privileged_k3s_on_loopback_and_mounts_nothing_of_the_agent():
    pod = yaml.safe_load(_osh("k3s.yaml"))
    (c,) = pod["spec"]["containers"]
    pins = json.loads((ROOT / "openshell.json").read_text())
    assert c["image"] == pins["k3s_image"] and "@sha256:" in c["image"] and c["securityContext"] == {"privileged": True}
    assert c["ports"] == [{"containerPort": pins["gateway_node_port"], "hostPort": 19870, "hostIP": "127.0.0.1"}]
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert set(mounts) == {"data", "manifests", "run", "varrun"} and mounts["manifests"]["readOnly"]   # config: uploaded
    vols = json.dumps(pod["spec"]["volumes"])
    assert "sock" not in vols and "/config" not in vols                              # never the socket, never the config


def test_the_openshell_chart_uses_exactly_the_pinned_images_with_telemetry_off():
    chart = yaml.safe_load(_osh("helmchart.yaml"))
    pins = json.loads((ROOT / "openshell.json").read_text())
    values = yaml.safe_load(chart["spec"]["valuesContent"])
    assert chart["spec"]["chart"] == pins["chart"]["ref"] and chart["spec"]["version"] == pins["chart"]["version"]
    for k, key in (("gateway", "gateway"), ("supervisor", "supervisor"), ("sandboxRuntime", "sandbox")):
        assert values[k]["image"]["digest"] == pins["images"][key].split("@")[1]
    assert values["server"]["telemetryEnabled"] is False and values["service"]["nodePort"] == pins["gateway_node_port"]


def test_the_sandbox_gets_its_config_by_upload_in_the_sre_workspace():
    tasks = (COLL / "roles" / "install" / "tasks" / "openshell_sandbox.yml").read_text()
    assert "driver-config-json" not in tasks and "persistent_volume_claim" not in tasks          # no host mounts
    assert "sandbox upload holmesgpt" in tasks and "/sandbox/sre-agent/.uploaded" in tasks
    assert tasks.count('environment: "{{ sre_osh_ws }}"') >= 5 and "workspace create --name sre" in tasks
    script = (ROOT / "templates" / "openshell" / "holmes-start.sh").read_text()
    assert script.index('until [ -f "$C/.uploaded" ]') < script.index("exec python -u server.py")


def _profile(name, base="https://llm.example.com:8443/v1/", am_auth=False):
    from urllib.parse import urlsplit
    p = _filters()["sre_pack"](str(V2))
    p["integrations"]["alertmanager"]["auth"] = am_auth
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(COLL / "roles" / "install" / "templates")),
                             undefined=jinja2.StrictUndefined)
    import re as _re
    env.filters["regex_replace"] = lambda v, pat, rep: _re.sub(pat, rep, v)
    env.filters["urlsplit"] = lambda url: urlsplit(url)
    return yaml.safe_load(env.get_template(f"openshell/profile-{name}.yaml.j2").render(sre_p=p, sre_llm_url=urlsplit(base)))


def test_provider_profiles_allow_only_the_model_calls_and_observer_reads():
    llm = _profile("llm")
    assert llm["id"] == "sre-llm" and llm["credentials"][0]["env_vars"] == ["OPENAI_API_KEY"]
    (ep,) = llm["endpoints"]
    assert (ep["host"], ep["port"]) == ("llm.example.com", 8443)
    assert {(r["allow"]["method"], r["allow"]["path"]) for r in ep["rules"]} == {
        ("GET", "/v1/models"), ("POST", "/v1/chat/completions"), ("POST", "/v1/responses")}
    assert _profile("llm", "http://10.0.0.5/v1")["endpoints"][0]["port"] == 80
    ops = _profile("ops")
    (ep,) = ops["endpoints"]
    assert ep["port"] == 19702 and all(r["allow"]["method"] == "GET" for r in ep["rules"])
    assert ops["binaries"] == [{"path": "/usr/bin/curl"}]


def test_the_sandbox_start_script_writes_placeholders_and_holds_no_secret():
    script = (ROOT / "templates" / "openshell" / "holmes-start.sh").read_text()
    assert '"$OBSERVER_TOKEN"' in script and "exec python -u server.py" in script
    assert 'S=/tmp/sre-secrets' in script and "umask 077" in script        # placeholders, private, in /tmp only
    assert "ACTIONS_HMAC_KEY" not in script and "OPENAI_API_KEY" not in script


def test_the_sandbox_runs_exactly_the_holmesgpt_image_sre_core_builds_from():
    import re as _re
    base = _re.search(r"^FROM (\S+)", (ROOT / "image" / "Containerfile").read_text(), _re.M).group(1)
    assert json.loads((ROOT / "images.json").read_text())["holmes"] == base and "@sha256:" in base
    assert 'image: "{{ sre_images.holmes }}"' in (COLL / "roles" / "install" / "tasks" / "openshell_sandbox.yml").read_text()



def test_a_sandboxed_agent_reaches_holmesgpt_through_the_gateway_with_its_ca():
    ca = "-----BEGIN CERTIFICATE-----\nPUBLIC\n-----END CERTIFICATE-----\nGATEWAY-CA\n"
    pod = yaml.safe_load(_render("pod.yaml.j2", "sandbox", ca=ca))
    cs = {c["name"]: c for c in pod["spec"]["containers"]}
    assert "holmes" not in cs                                                      # HolmesGPT is the sandbox
    assert pod["spec"]["hostAliases"] == [{"ip": "192.168.127.254", "hostnames": ["sre--holmesgpt--api.openshell.localhost"]}]
    env = {e["name"]: e.get("value") for e in cs["bridge"]["env"]}
    assert env["SSL_CERT_FILE"] == "/etc/sre-openshell/ca-bundle.pem" and env["HOLMES_URL"].startswith("https://sre--holmesgpt--api")
    assert {"name": "openshell-ca", "mountPath": "/etc/sre-openshell", "readOnly": True} in cs["bridge"]["volumeMounts"]
    secret = next(d for d in yaml.safe_load_all(_render("secrets.yaml.j2", "sandbox", ca=ca))
                  if d["metadata"]["name"].endswith("-openshell-ca"))
    assert secret["stringData"]["ca-bundle.pem"] == ca
    plan = yaml.safe_load(_render("pod.yaml.j2", "sandbox"))                       # --check: no CA read yet, no wiring
    assert "hostAliases" not in plan["spec"] and "openshell-ca" not in _render("secrets.yaml.j2", "sandbox")



def test_alertmanager_auth_is_a_placed_credential_in_the_ops_profile():
    ops = _profile("ops", am_auth=True)
    assert {"name": "alertmanager", "env_vars": ["ALERTMANAGER_BASIC"], "required": True, "auth_style": "header",
            "header_name": "authorization"} in ops["credentials"]
    am = [e for e in ops["endpoints"] if e["port"] == 19701]
    assert am and am[0]["host"] == "host.openshell.internal" and all(r["allow"]["method"] == "GET" for r in am[0]["rules"])
    assert len(_profile("ops")["credentials"]) == 1
    script = (ROOT / "templates" / "openshell" / "holmes-start.sh").read_text()
    assert 'printf \'Authorization: Basic %s\' "$ALERTMANAGER_BASIC"' in script
