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


def _render(name, placement="sandbox", toolset_env=None, ca=None, edit=None, **extra):
    p = _filters()["sre_pack"](str(V2))
    p["holmes"]["placement"] = placement
    if edit:
        edit(p)
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(COLL / "roles" / "install" / "templates")),
                             undefined=jinja2.StrictUndefined)
    env.filters["to_json"] = json.dumps
    import base64 as _b64
    env.filters["b64decode"] = lambda v: _b64.b64decode(v).decode()
    from urllib.parse import urlsplit
    env.filters["urlsplit"] = lambda url, part: getattr(urlsplit(url), part)
    values = dict(
        sre_p=p, sre_image="ghcr.io/deftfolk/sre-core@sha256:" + "a" * 64, sre_image_core_dir="/opt/sre-core",
        sre_config_dir="/h/.deftfolk/sre/config", sre_state="/h/.deftfolk/sre", sre_secrets_dir="/h/secrets",
        sre_core_dir="/h/sre-core", sre_python="/usr/bin/python3",
        sre_holmes_url="https://sre--holmesgpt--api.openshell.localhost:19705",
        sre_holmes_host="sre--holmesgpt--api.openshell.localhost:19705",
        sre_spec_sha="x", sre_images=json.loads((ROOT / "images.json").read_text()),
        sre_sec={"holmes_api_key": "h", "holmes_approval_key": "A", "observer_token": "o"},
        sre_toolset_env=toolset_env or {},
        sre_osh_ca_bundle=ca or "", sre_osh=json.loads((ROOT / "openshell.json").read_text()),
        sre_ids={"approver_ids": ["a" * 26]}, sre_model_env={"OPENAI_API_BASE": "http://m", "OPENAI_API_KEY": "mk"})
    from sre_core import pack as packs
    values.update(sre_bridge={"github": packs.github_enabled(p), "github_files": dict(packs.GITHUB_SECRET_FILES),
                              "liveness": packs.heartbeat_probe(p)}, sre_github_sec={})
    values.update(extra)
    return env.get_template(name).render(**values)


def _containers(placement, toolset_env=None):
    pod = yaml.safe_load(_render("pod.yaml.j2", placement, toolset_env))
    return {c["name"]: c for c in pod["spec"]["containers"]}, pod


def test_the_bridge_holds_no_signing_key_no_model_key_and_holmesgpt_is_its_sandbox():
    cs, _ = _containers("sandbox")
    assert "holmes" not in cs and "bridge" in cs                          # HolmesGPT is always its sandbox
    env = {e["name"] for e in cs["bridge"]["env"]}
    assert "ACTIONS_HMAC_KEY" not in env and "ACTIONS_APPROVER_IDS" in env   # it answers write pauses from chat
    secrets = _render("secrets.yaml.j2", "sandbox")
    assert "OPENAI_API_KEY" not in secrets and "observer-header" not in secrets   # the sandbox's are providers
    assert "ACTIONS_HMAC_KEY" not in secrets and "holmes_approval" not in secrets.lower()


def test_every_container_is_non_root_read_only_and_ports_bind_loopback():
    cs, pod = _containers("pod")
    for c in [*cs.values(), *pod["spec"]["initContainers"]]:
        sc = c["securityContext"]
        assert sc["readOnlyRootFilesystem"] and not sc["allowPrivilegeEscalation"] and "ALL" in sc["capabilities"]["drop"]
    for c in cs.values():
        assert c["securityContext"]["runAsNonRoot"]
        assert all(p.get("hostIP") == "127.0.0.1" for p in c.get("ports", []))
    assert "OPENAI_API_KEY" not in {e["name"] for e in cs["bridge"]["env"]}   # the model key stays with HolmesGPT
    assert {"containerPort": 19704, "hostPort": 19704, "hostIP": "127.0.0.1"} in cs["bridge"]["ports"]  # the slash command
    assert not any(n.startswith("temporal") for n in cs)                    # no Temporal since 3.0


def test_the_observer_runs_in_the_pod_and_no_launchd_job_remains():
    # 3.3: on Podman every part is a container; the observer reads Podman through the mounted socket only
    pod = yaml.safe_load(_render("pod.yaml.j2", "sandbox"))
    cs = {c["name"]: c for c in pod["spec"]["containers"]}
    obs = cs["observer"]
    assert "sre_core.observer" in " ".join(obs.get("command", []) + obs.get("args", []))
    mounts = {m["name"]: m for m in obs["volumeMounts"]}
    assert mounts["podman-socket"]["readOnly"] and mounts["podman-socket"]["mountPath"] == "/run/sre-podman.sock"
    assert obs["securityContext"]["runAsUser"] == 65534 and obs["securityContext"]["runAsGroup"] == 0
    assert not any("podman-socket" in str(c.get("volumeMounts")) for n, c in cs.items() if n != "observer")
    templates = {f.name for f in (COLL / "roles" / "install" / "templates").iterdir()}
    assert not any(t.endswith(".plist.j2") for t in templates)
    tasks = (COLL / "roles" / "install" / "tasks" / "podman.yml").read_text()
    assert "sre-actuator" in tasks and "sre-flow-worker" in tasks              # an upgrade removes the old host jobs


def test_holmesgpt_runs_with_upstream_tool_approval_and_a_stable_signing_key():
    tasks = (COLL / "roles" / "install" / "tasks" / "openshell_sandbox.yml").read_text()
    assert 'ENABLE_CHAT_API_TOOL_APPROVAL: "true"' in tasks
    assert "'HOLMES_APPROVAL_SIGNING_KEY': sre_sec.holmes_approval_key" in tasks             # secret_env, not argv
    assert "holmes_approval_key" in (COLL / "roles" / "install" / "tasks" / "common.yml").read_text()


@pytest.mark.skipif(not shutil.which("ansible-playbook"), reason="ansible not installed")
def test_the_playbooks_pass_ansible_syntax_check():
    for pb in ("install", "down", "test", "install_openshift", "down_openshift", "test_openshift",
               "install_kubernetes", "down_kubernetes", "test_kubernetes"):
        import os
        out = subprocess.run([shutil.which("ansible-playbook"), "--syntax-check", str(COLL / "playbooks" / f"{pb}.yml")],
                             env={**os.environ, "ANSIBLE_COLLECTIONS_PATH": str(ROOT), "ANSIBLE_LOCALHOST_WARNING": "False"},
                             capture_output=True, text=True, timeout=120)
        assert out.returncode == 0, out.stdout + out.stderr


def test_every_container_has_limits_and_a_liveness_probe_and_bundled_monitoring_is_in_the_pod():
    cs, pod = _containers("pod")
    assert {"bridge", "prometheus", "alertmanager"} <= set(cs) and "holmes" not in cs
    for c in cs.values():
        assert c["resources"]["limits"]["memory"] and (c["livenessProbe"].get("httpGet") or c["livenessProbe"]["exec"])
    for name in ("prometheus", "alertmanager"):                 # no curl in these images: Podman's httpGet would always fail
        assert cs[name]["livenessProbe"]["exec"]["command"][0] == "wget"
    assert cs["prometheus"]["image"].split("@")[1].startswith("sha256:")
    assert {"name": "ALERTMANAGER_URL", "value": "http://127.0.0.1:9093"} in cs["bridge"]["env"]
    assert cs["prometheus"]["ports"][0] == {"containerPort": 9090, "hostPort": 19700, "hostIP": "127.0.0.1"}


def test_toolset_credentials_never_reach_the_agent_pod():
    creds = {"SRE_TOOLSET_LOKI_KEY": "glsa-secret"}                   # they go to the sandbox as provider placeholders
    pod, secrets = _render("pod.yaml.j2", "sandbox", creds), _render("secrets.yaml.j2", "sandbox", creds)
    assert "SRE_TOOLSET_LOKI_KEY" not in pod and "glsa-secret" not in pod and "glsa-secret" not in secrets
    assert pod == _render("pod.yaml.j2", "sandbox", {})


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
    assert {"containerPort": pins["gateway_node_port"], "hostPort": 19870, "hostIP": "127.0.0.1"} in c["ports"]
    assert all(p["hostIP"] == "127.0.0.1" for p in c["ports"])            # the k3s API for the observer: loopback too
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
    assert 'sandbox upload "{{ sre_holmes_name }}"' in tasks and "/sandbox/sre-agent/.uploaded" in tasks
    assert tasks.count('environment: "{{ sre_osh_ws }}"') >= 5 and "workspace create --name {{ sre_osh_workspace }}" in tasks
    script = (ROOT / "templates" / "openshell" / "holmes-start.sh").read_text()
    assert script.index('until [ -f "$C/.uploaded" ]') < script.index("exec python -u server.py")


def _profile(name, base="https://llm.example.com:8443/v1/", am_auth=False):
    from urllib.parse import urlsplit
    p = _filters()["sre_pack"](str(V2))
    p["integrations"]["alertmanager"]["auth"] = am_auth
    if name == "ops":                                   # rendered by the core from the pack (render.ops_profile)
        from sre_core import render
        return yaml.safe_load(render.ops_profile(p))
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
    obs, bridge = ops["endpoints"]                     # the observer and the bridge's incident memory, both read-only
    assert obs["port"] == 19702 and all(r["allow"]["method"] == "GET" for r in obs["rules"])
    assert bridge["port"] == 19703 and {r["allow"]["path"] for r in bridge["rules"]} == {
        "/v1/incidents", "/v1/incidents/**", "/v1/investigations"}
    assert all(r["allow"]["method"] == "GET" for r in bridge["rules"])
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


def test_the_start_script_keeps_one_newline_between_joined_ca_files(tmp_path):
    # live (2026-12-27): a CA file without a trailing newline ran into the next certificate, and HolmesGPT's Python
    # refused the whole bundle (ssl.SSLError PEM lib), so the server crashed at start
    script = (ROOT / "templates" / "openshell" / "holmes-start.sh").read_text()
    block = script[script.index('for f in "${SSL_CERT_FILE'):script.index('done > "$B"') + len('done > "$B"')]
    (tmp_path / "trust").mkdir()
    (tmp_path / "sys.pem").write_text("-----BEGIN CERTIFICATE-----\nA\n-----END CERTIFICATE-----")
    (tmp_path / "trust" / "c.pem").write_text("-----BEGIN CERTIFICATE-----\nB\n-----END CERTIFICATE-----")
    out = subprocess.run(["sh", "-c", f'C="{tmp_path}"; B="{tmp_path}/b.pem"; SSL_CERT_FILE="{tmp_path}/sys.pem"\n{block}'],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    text = (tmp_path / "b.pem").read_text()
    assert "-----END CERTIFICATE----------BEGIN" not in text and text.count("-----BEGIN CERTIFICATE-----") == 2


def test_the_pod_aliases_the_holmes_host_of_its_own_workspace_and_sets_no_webhook_without_a_secret():
    # live (2026-12-29): a test pack in workspace sre-podtest got the alias of the default workspace, so the bridge
    # dialled its own loopback; and with no webhook secret the bridge still got the chat URL as a webhook
    template = (ROOT / "ansible_collections/deftfolk/sre_core/roles/install/templates/pod.yaml.j2").read_text()
    assert "sre_holmes_host.split(':')[0]" in template and "hostnames: [sre--holmesgpt--api" not in template
    secrets = _render("secrets.yaml.j2", "sandbox")
    assert 'MATTERMOST_WEBHOOK_URL: ""' in secrets or "MATTERMOST_WEBHOOK_URL: ''" in secrets


def test_a_products_plugin_gets_its_environment_and_read_only_host_directories_in_the_observer():
    # 3.3: the observer is a container, so a product's plugin reading host state needs it mounted (read-only)
    pod = yaml.safe_load(_render("pod.yaml.j2", "sandbox", sre_extra_env={"PRODUCT_DIR": "/h/product"},
                                 sre_observer_mounts=["/h/product"]))
    cs = {c["name"]: c for c in pod["spec"]["containers"]}
    assert {"name": "PRODUCT_DIR", "value": "/h/product"} in cs["observer"]["env"]
    (m,) = [m for m in cs["observer"]["volumeMounts"] if m["mountPath"] == "/h/product"]
    assert m["readOnly"] is True
    (v,) = [v for v in pod["spec"]["volumes"] if v["name"] == m["name"]]
    assert v["hostPath"] == {"path": "/h/product", "type": "Directory"}
    assert not any(mm["mountPath"] == "/h/product" for n, c in cs.items() if n != "observer" for mm in c.get("volumeMounts", []))


def test_an_alertmanager_behind_basic_auth_reaches_the_bridge_and_the_observer_as_a_file():
    # an adopter found (2026-12-29): with auth on, only HolmesGPT's sandbox got the credential; the bridge's polls got 401
    import base64
    def auth(p):
        p["integrations"]["alertmanager"]["auth"] = True
    sec = {"holmes_api_key": "h", "holmes_approval_key": "A", "observer_token": "o",
           "alertmanager_basic_b64": base64.b64encode(b"am:pw").decode()}
    pod = yaml.safe_load(_render("pod.yaml.j2", "sandbox", edit=auth, sre_sec=sec))
    cs = {c["name"]: c for c in pod["spec"]["containers"]}
    for name in ("bridge", "observer"):
        assert {"name": "ALERTMANAGER_BASIC_AUTH_FILE", "value": "/etc/sre-alertmanager/basic"} in cs[name]["env"], name
        assert {"name": "alertmanager-basic", "mountPath": "/etc/sre-alertmanager", "readOnly": True} in cs[name]["volumeMounts"]
    assert not any(m["name"] == "alertmanager-basic" for n, c in cs.items() if n not in ("bridge", "observer")
                   for m in c.get("volumeMounts", []))
    secrets = [d for d in yaml.safe_load_all(_render("secrets.yaml.j2", "sandbox", edit=auth, sre_sec=sec)) if d]
    (basic,) = [d for d in secrets if d["metadata"]["name"].endswith("-alertmanager-basic")]
    assert basic["stringData"]["basic"] == "am:pw"
    plain = [d for d in yaml.safe_load_all(_render("secrets.yaml.j2", "sandbox")) if d]
    assert not any(d["metadata"]["name"].endswith("-alertmanager-basic") for d in plain)    # only with auth on


def test_the_bridge_container_holds_the_observer_token_for_the_incident_memory_routes():
    pod = yaml.safe_load(_render("pod.yaml.j2", "sandbox"))
    bridge = next(c for c in pod["spec"]["containers"] if c["name"] == "bridge")
    assert {"name": "observer-token", "mountPath": "/etc/sre-observer", "readOnly": True} in bridge["volumeMounts"]
    assert {"name": "SRE_HISTORY_TOKEN_FILE", "value": "/etc/sre-observer/token"} in bridge["env"]


def test_the_observer_container_reads_the_hosts_state_root_and_only_the_directories_the_pack_names():
    # an adopter found (2026-12-29): in the container ~ is /tmp, so textfile metrics, deploy history and test report read nothing
    pod = yaml.safe_load(_render("pod.yaml.j2", "sandbox", sre_obs_state_root="/h/.product",
                                 sre_obs_state_dirs=["/h/.product/observer/textfile", "/h/.product/deploy"]))
    obs = {c["name"]: c for c in pod["spec"]["containers"]}["observer"]
    assert {"name": "SRE_STATE_ROOT", "value": "/h/.product"} in obs["env"]
    mounts = {m["mountPath"]: m for m in obs["volumeMounts"]}
    assert mounts["/h/.product/observer/textfile"]["readOnly"] and mounts["/h/.product/deploy"]["readOnly"]
    assert "/h/.product" not in mounts                                   # never the whole state root (secrets/)


def _github_on(p):
    p["integrations"]["github"] = {"enabled": True}


def test_github_issues_on_podman_mount_the_incident_apps_files_where_the_bridge_reads_them():
    # an adopter found (2026-12-29): GITHUB_SECRET_DIR was never mounted, so every issue failed with github enabled
    files = {"app-id": "123", "installation-id": "456", "app.pem": "-----BEGIN X-----\nk\n-----END X-----\n"}
    text = _render("secrets.yaml.j2", edit=_github_on, sre_github_sec=files)
    sec = {d["metadata"]["name"]: d for d in yaml.safe_load_all(text)}
    gh = [d for n, d in sec.items() if n.endswith("-github")][0]
    assert gh["stringData"] == files                                      # the PEM keeps its trailing newline
    pod = yaml.safe_load(_render("pod.yaml.j2", edit=_github_on))
    bridge = {c["name"]: c for c in pod["spec"]["containers"]}["bridge"]
    assert {"name": "GITHUB_SECRET_DIR", "value": "/run/secrets/github"} in bridge["env"]
    assert {"name": "github-app", "mountPath": "/run/secrets/github", "readOnly": True} in bridge["volumeMounts"]
    assert any(v["name"] == "github-app" and v["secret"]["secretName"].endswith("-github") for v in pod["spec"]["volumes"])


def test_github_off_mounts_nothing_and_the_viewers_are_passed():
    pod = yaml.safe_load(_render("pod.yaml.j2"))
    bridge = {c["name"]: c for c in pod["spec"]["containers"]}["bridge"]
    assert not any(m["name"] == "github-app" for m in bridge["volumeMounts"])
    assert any(e["name"] == "CHATOPS_VIEWER_IDS" for e in bridge["env"])
    sec = list(yaml.safe_load_all(_render("secrets.yaml.j2", sre_ids={"viewer_ids": ["v" * 26]})))
    assert sec[0]["stringData"]["CHATOPS_VIEWER_IDS"] == "v" * 26 and not any(d["metadata"]["name"].endswith("-github") for d in sec)


def test_the_bridges_liveness_is_its_main_loops_heartbeat():
    pod = yaml.safe_load(_render("pod.yaml.j2"))
    probe = {c["name"]: c for c in pod["spec"]["containers"]}["bridge"]["livenessProbe"]
    assert "httpGet" not in probe and "/var/lib/ops-agent/heartbeat" in " ".join(probe["exec"]["command"])


@pytest.mark.skipif(not shutil.which("ansible-playbook"), reason="ansible not installed")
def test_a_first_install_plans_in_check_mode_and_writes_nothing(tmp_path):
    # an adopter found (2026-12-29): --check on a host never installed failed reading secrets and config it had not made
    import os
    shutil.copytree(V2.parent, tmp_path / "pack")
    d = json.loads((tmp_path / "pack" / "pack.json").read_text())
    d["namespace"]["state_root"] = "~/.sre-check"
    (tmp_path / "pack" / "pack.json").write_text(json.dumps(d))
    (tmp_path / "secrets").mkdir(mode=0o700)
    extra = {"sre_pack_file": str(tmp_path / "pack" / "pack.json"), "sre_secrets_dir": str(tmp_path / "secrets"),
             "sre_core_dir": str(ROOT), "sre_image": "ghcr.io/deftfolk/sre-core@sha256:" + "a" * 64}
    out = subprocess.run([shutil.which("ansible-playbook"), "--check", str(COLL / "playbooks" / "install.yml"), "-e", json.dumps(extra)],
                         env={**os.environ, "HOME": str(tmp_path), "ANSIBLE_LOCAL_TEMP": str(tmp_path / ".atmp"),
                              "ANSIBLE_COLLECTIONS_PATH": str(ROOT), "ANSIBLE_LOCALHOST_WARNING": "False"},
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-2000:]
    assert "first install: the pack is valid" in out.stdout and "failed=0" in out.stdout
    assert not (tmp_path / ".sre-check").exists() and list((tmp_path / "secrets").iterdir()) == []


def test_no_role_hardcodes_the_sandbox_name_or_the_workspace():
    # an adopter found (2026-12-29): test.yml probed sre--holmesgpt-- while the pack named sandbox "holmes", so a good
    # install rolled back; down.yml stopped "holmesgpt" in workspace "sre" whatever the pack said
    import re
    bad = re.compile(r"\bsre--holmesgpt--|OPENSHELL_WORKSPACE=sre\b|sandbox (?:get|stop|delete|create) holmesgpt\b"
                     r"|--name holmesgpt\b")
    hits = [f"{p.relative_to(COLL)}:{i}" for p in sorted((COLL / "roles").rglob("*")) if p.suffix in (".yml", ".j2", ".sh")
            for i, line in enumerate(p.read_text().splitlines(), 1) if bad.search(line)]
    assert hits == []
    for role in ("test", "down"):
        text = (COLL / "roles" / role / "tasks" / "podman.yml").read_text()
        assert "osh.workspace | default('sre')" in text and "(sre_p.holmes.sandbox | default({})).name" in text


@pytest.mark.parametrize("phase, calls", [("Stopped", "sandbox start holmesgpt"), ("Suspended", "sandbox resume holmesgpt"),
                                          ("Ready", "")])
def test_install_brings_back_a_sandbox_that_down_or_a_node_restart_stopped(tmp_path, phase, calls):
    # live (2026-12-31): a sandbox stopped by `down` or a node restart kept its spec hash, so install skipped it and
    # waited for Ready until it failed; Deftfolk's HolmesGPT sat Stopped for a day
    import os
    import jinja2
    tasks = yaml.safe_load((COLL / "roles" / "install" / "tasks" / "openshell_sandbox.yml").read_text())
    task = next(t for t in tasks if t.get("name") == "Converge the HolmesGPT sandbox")
    env_ = jinja2.Environment()
    env_.filters["quote"] = lambda x: "'" + str(x) + "'"
    env_.globals["lookup"] = lambda *a: "true"
    env_.filters["bool"] = bool
    log = tmp_path / "calls"
    cli = tmp_path / "os"
    cli.write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
    cli.chmod(0o755)
    sandbox = {"name": "holmesgpt", "phase": phase, "annotations": {"sre-core/spec-sha256": "h"}}
    cmd = env_.from_string(task["ansible.builtin.shell"]["cmd"]).render(
        have_hash="h", want_hash="h", sandbox=sandbox, current=[sandbox], has_annotation=True, has_env_from=True,
        spec_hash="h", sre_osh_os=str(cli), sre_p={"install": {"secret_prefix": "p"}},
        s={"name": "holmesgpt", "cpu": "1", "memory": "1Gi", "image": "i", "policy": "p", "start": "s",
           "providers": [], "secret_env": {}, "env": {}, "services": []})
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env=os.environ)
    assert out.returncode == 0, out.stderr
    assert (log.read_text().strip() if log.exists() else "") == calls
    assert ("STARTED" in out.stdout) == bool(calls) and "RECREATED" not in out.stdout
    changed = task["changed_when"]
    assert "'STARTED' in sre_osh_sandbox_run.stdout" in changed                   # a start is reported as a change
    follow = {t["name"]: t for t in tasks if "name" in t}
    assert follow["A sandbox stuck short of Ready is stopped and started once"]["when"].endswith(
        r"is not search('Phase:\s+Ready')")
