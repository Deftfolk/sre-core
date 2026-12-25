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


def _render(name, placement="sandbox", signer="actuator"):
    p = _filters()["sre_pack"](str(V2))
    p["holmes"]["placement"], p["actions"]["signer"] = placement, signer
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(COLL / "roles" / "install" / "templates")),
                             undefined=jinja2.StrictUndefined)
    env.filters["to_json"] = json.dumps
    from urllib.parse import urlsplit
    env.filters["urlsplit"] = lambda url, part: getattr(urlsplit(url), part)
    return env.get_template(name).render(
        sre_p=p, sre_image="ghcr.io/deftfolk/sre-core@sha256:" + "a" * 64, sre_image_core_dir="/opt/sre-core",
        sre_config_dir="/h/.deftfolk/sre/config", sre_state="/h/.deftfolk/sre", sre_secrets_dir="/h/secrets",
        sre_core_dir="/h/sre-core", sre_python="/usr/bin/python3", sre_actuator_mode="dry-run",
        sre_chat_host_url="http://127.0.0.1:8065", sre_holmes_url="https://default--holmesgpt--api.openshell.localhost:19705",
        sre_spec_sha="x", sre_images=json.loads((ROOT / "images.json").read_text()), sre_sec={"holmes_api_key": "h", "observer_token": "o", "actions_hmac_key": "K"},
        sre_ids={"approver_ids": ["a" * 26]}, sre_model_env={"OPENAI_API_BASE": "http://m", "OPENAI_API_KEY": "mk"})


def _containers(placement, signer):
    pod = yaml.safe_load(_render("pod.yaml.j2", placement, signer))
    return {c["name"]: c for c in pod["spec"]["containers"]}, pod


def test_the_bridge_never_holds_the_signing_key_when_the_actuator_signs():
    cs, _ = _containers("sandbox", "actuator")
    assert "holmes" not in cs and "bridge" in cs                          # HolmesGPT is in its sandbox
    assert "ACTIONS_HMAC_KEY" not in {e["name"] for e in cs["bridge"]["env"]}
    assert "ACTIONS_HMAC_KEY" not in _render("secrets.yaml.j2", "sandbox", "actuator")
    cs, _ = _containers("pod", "bridge")
    assert "holmes" in cs and "ACTIONS_HMAC_KEY" in {e["name"] for e in cs["bridge"]["env"]}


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
    assert {"holmes", "bridge", "prometheus", "alertmanager"} <= set(cs)
    for c in cs.values():
        assert c["resources"]["limits"]["memory"] and (c["livenessProbe"].get("httpGet") or c["livenessProbe"]["exec"])
    for name in ("prometheus", "alertmanager"):                 # no curl in these images: Podman's httpGet would always fail
        assert cs[name]["livenessProbe"]["exec"]["command"][0] == "wget"
    assert cs["prometheus"]["image"].split("@")[1].startswith("sha256:")
    assert {"name": "ALERTMANAGER_URL", "value": "http://127.0.0.1:9093"} in cs["bridge"]["env"]
    assert cs["prometheus"]["ports"][0] == {"containerPort": 9090, "hostPort": 19700, "hostIP": "127.0.0.1"}
