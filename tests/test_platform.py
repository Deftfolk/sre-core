"""The OpenShell platform view: only the pack's sandboxes, and a resume that refuses a running one."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import pack  # noqa: E402
from sre_core.executors import Context, sandbox_resume  # noqa: E402
from sre_core.observer import config, platform as plat  # noqa: E402
from sre_core.observer import kube  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json"

SANDBOX = {
    "metadata": {"name": "sre--demo-agent", "namespace": "apps",
                 "labels": {"openshell.ai/sandbox-name": "demo-agent", "openshell.ai/sandbox-workspace": "sre",
                            "openshell.ai/sandbox-id": "abc"},
                 "annotations": {"agents.x-k8s.io/pod-name": "sre--demo-agent"}},
    "spec": {"operatingMode": "Suspended"},
    "status": {"conditions": [{"type": "Ready", "status": "False"}]},
}
OTHER = {
    "metadata": {"name": "sre--other", "namespace": "apps",
                 "labels": {"openshell.ai/sandbox-name": "other", "openshell.ai/sandbox-workspace": "sre"}},
    "spec": {"operatingMode": "Running"},
    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
}


@pytest.fixture
def api(tmp_path, monkeypatch):
    loaded = json.loads(V2.read_text())
    loaded["observer"]["platform"] = {
        "namespaces": ["apps"],
        "sandboxes": ["demo-agent"],
        "deployments": [{"namespace": "apps", "name": "gateway", "role": "gateway"}],
    }
    config.configure(loaded, token_file=tmp_path / "token", state_root=tmp_path)

    def fake(path: str):
        if path == "/apis/apps/v1/namespaces/apps/deployments/gateway":
            return {"spec": {"replicas": 1}, "status": {"readyReplicas": 1}}
        if path == "/apis/agents.x-k8s.io/v1beta1/namespaces/apps/sandboxes":
            return {"items": [SANDBOX, OTHER]}
        if path.startswith("/api/v1/namespaces/apps/pods?"):
            return {"items": []}
        raise AssertionError(path)

    monkeypatch.setattr(kube, "_get", fake)


def test_platform_metrics_count_a_ready_deployment_and_a_suspended_sandbox(api):
    lines = plat.metric_lines()
    assert '__P__sandbox_ready{sandbox="demo-agent",workspace="sre"} 0' in lines
    assert '__P__platform_ready{role="gateway",namespace="apps",name="gateway"} 1' in lines


def test_platform_and_sandboxes_hide_sandboxes_the_pack_does_not_own(api):
    assert json.loads(plat.cmd_platform())[0]["ready"] == 1
    rows = json.loads(plat.cmd_sandboxes())
    assert [r["name"] for r in rows] == ["demo-agent"]
    assert rows[0]["phase"] == "Suspended"
    assert "other" not in json.dumps(rows)


def test_a_frozen_pack_still_names_the_platform(tmp_path):
    from sre_core.pack import _freeze
    loaded = json.loads(V2.read_text())
    loaded["observer"]["platform"] = {
        "namespaces": ["apps"], "sandboxes": ["demo-agent"],
        "deployments": [{"namespace": "apps", "name": "gateway", "role": "gateway"}]}
    config.configure(_freeze(loaded), token_file=tmp_path / "token", state_root=tmp_path)
    assert config.PLATFORM["sandboxes"] == frozenset({"demo-agent"})
    assert config.PLATFORM["namespaces"] == ("apps",)


def test_a_pack_platform_must_name_real_objects():
    d = json.loads(V2.read_text())
    d["observer"]["platform"] = {
        "namespaces": ["apps"], "sandboxes": ["demo-agent"],
        "deployments": [{"namespace": "apps", "name": "gateway", "role": "gateway"}]}
    assert pack.validate(d) == []
    d["observer"]["platform"]["deployments"] = [{"namespace": "Bad", "name": "gateway", "role": "gateway"}]
    assert any("deployments" in x for x in pack.validate(d))


def test_holmes_resume_does_not_call_holmes():
    from sre_core.executors import holmes_resume
    proposal = {"params": {"target": "demo-agent"}, "trigger": {"fingerprint": "abcdef1234"}}
    status, detail = holmes_resume(Context(None, {}, None, Path("."), Path("."), "dry-run", {}), proposal)
    assert status == "dry-run" and "demo-agent" in detail
    status, detail = holmes_resume(Context(None, {}, None, Path("."), Path("."), "execute", {}), proposal)
    assert status == "refused" and "re-reads" in detail


def test_resume_dry_run_does_not_call_the_api(monkeypatch):
    monkeypatch.setenv("SANDBOX_NAMESPACE", "apps")
    monkeypatch.setenv("SANDBOX_RESTART_TARGETS", "demo-agent")
    status, detail = sandbox_resume(Context(None, {}, None, Path("."), Path("."), "dry-run", {}),
                                    {"params": {"target": "demo-agent"}})
    assert status == "dry-run" and "demo-agent" in detail


def test_an_mcp_write_is_held_for_the_chat_client():
    from sre_core.guards import Catalog, parse_catalog
    from sre_core.proposals import approval_decisions, card_text, card_verdict, investigate, mcp_match
    cat = Catalog({"resume_sandbox": {
        "kind": "holmes_resume",
        "mcp": {"tools": ["resources_create_or_update"], "match": "demo-agent"},
        "targets": {"demo-agent": {"level": "APPROVE", "alerts": {"SandboxSuspended": {}}}},
    }})
    assert mcp_match(cat, "pods_delete", {"name": "demo-agent"}) is None
    assert mcp_match(cat, "resources_create_or_update", {"name": "sre--demo-agent"}) == ("resume_sandbox", "demo-agent")
    queued = []
    history = [{"role": "system", "content": "s"}, {"role": "assistant", "content": "paused"}]

    def send(body):
        assert body["enable_tool_approval"] is True and "tool_decisions" not in body
        yield "approval_required", {"pending_approvals": [{
            "tool_call_id": "call-1", "tool_name": "resources_create_or_update",
            "description": "set demo-agent running", "params": {"name": "sre--demo-agent"}}],
            "conversation_history": history}

    alert = {"fingerprint": "abcdef1234", "labels": {"alertname": "SandboxSuspended"}}
    out = investigate("ask", alert, cat, "m", send, queued.append)
    assert queued == [] and out["proposals"] == []
    pause = out["pause"]
    call = pause["calls"][0]
    assert call["action"] == "resume_sandbox" and call["target"] == "demo-agent" and call["tool_call_id"] == "call-1"
    assert pause["conversation_history"] == history
    assert approval_decisions(cat, pause, True) == [{"tool_call_id": "call-1", "approved": True}]
    assert approval_decisions(cat, pause, False)[0]["approved"] is False
    other = {"fingerprint": "abcdef1234", "labels": {"alertname": "DiskFull"}}

    def send_other(body):
        yield "approval_required", {"pending_approvals": [{
            "tool_call_id": "call-1", "tool_name": "resources_create_or_update",
            "description": "set demo-agent running", "params": {"name": "sre--demo-agent"}}],
            "conversation_history": history}

    held = investigate("ask", other, cat, "m", send_other, queued.append)["pause"]
    assert held["calls"][0]["action"] == "" and approval_decisions(cat, held, True)[0]["approved"] is False
    text = card_text(pause["calls"])
    post = {"id": "p" * 26, "user_id": "b" * 26, "channel_id": "c" * 26, "message": text, "edit_at": 0,
            "props": {"sre_holmes_pause": "1"}}
    stored = {**pause, "message": text, "channel_id": "c" * 26, "prop": "sre_holmes_pause", "prop_value": "1"}
    mark = {"post_id": "p" * 26, "user_id": "a" * 26, "emoji_name": "white_check_mark", "delete_at": 0}
    deny = {"post_id": "p" * 26, "user_id": "a" * 26, "emoji_name": "x", "delete_at": 0}
    assert card_verdict(post, [mark, deny], stored, ["a" * 26], "b" * 26) == "denied"
    assert card_verdict(post, [mark], stored, ["a" * 26], "b" * 26) == "approved"
    assert card_verdict({**post, "edit_at": 5}, [mark], stored, ["a" * 26], "b" * 26) == "invalid"
    assert card_verdict(post, [mark], stored, ["z" * 26], "b" * 26) == "pending"
    parsed = parse_catalog({"actions": cat.actions}, {"holmes_resume"})
    assert parsed.actions["resume_sandbox"]["mcp"]["match"] == "demo-agent"


def _cli(tmp_path, phases):
    import os
    import stat
    script = tmp_path / "openshell"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys\n"
        "pathlib.Path(os.environ['CLI_LOG']).open('a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "if os.environ.get('OPENSHELL_OIDC_CLIENT_SECRET') != 'sekret':\n"
        "    sys.exit(9)\n"
        "if 'add' in sys.argv:\n"
        "    pathlib.Path(os.environ['XDG_CONFIG_HOME']).joinpath('added').write_text('1')\n"
        "if 'get' in sys.argv:\n"
        "    if os.environ.get('CLI_GET_NEEDS_ADD') == '1' and not pathlib.Path(os.environ['XDG_CONFIG_HOME']).joinpath('added').exists():\n"
        "        print('OIDC token refresh failed: no refresh token available', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    print('  Phase: ' + os.environ['CLI_PHASE'])\n"
        "    home = pathlib.Path(os.environ['XDG_CONFIG_HOME'])\n"
        "    meta = home / 'openshell' / 'gateways' / os.environ['OPENSHELL_GATEWAY'] / 'metadata.json'\n"
        "    meta.parent.mkdir(parents=True, exist_ok=True)\n"
        "    meta.write_text('{}')\n"
        "if 'exec' in sys.argv and 'healthz' in ' '.join(sys.argv):\n"
        "    sys.exit(0 if os.environ.get('CLI_HEALTH') != 'down' else 1)\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_openshell_start_uses_the_gateway_for_a_stopped_sandbox(tmp_path, monkeypatch):
    import os
    import subprocess
    from sre_core.executors import openshell_start
    secret = tmp_path / "secret"
    secret.write_text("sekret\n")
    log = tmp_path / "log"
    cli = _cli(tmp_path, "Stopped")
    monkeypatch.setenv("SANDBOX_RESTART_TARGETS", "demo-agent")
    monkeypatch.setenv("OPENSHELL_CLI", str(cli))
    monkeypatch.setenv("OPENSHELL_WORKSPACE", "lab")
    monkeypatch.setenv("OPENSHELL_GATEWAY", "gw")
    monkeypatch.setenv("OPENSHELL_GATEWAY_ENDPOINT", "https://gateway.example")
    monkeypatch.setenv("OPENSHELL_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("OPENSHELL_OIDC_CLIENT_ID", "client")
    monkeypatch.setenv("OPENSHELL_OIDC_AUDIENCE", "api")
    monkeypatch.setenv("OPENSHELL_OIDC_CLIENT_SECRET_FILE", str(secret))
    monkeypatch.setenv("OPENSHELL_GATEWAY_INSECURE", "1")
    monkeypatch.setenv("CLI_LOG", str(log))
    monkeypatch.setenv("CLI_PHASE", "Stopped")

    class IO:
        def run(self, argv, timeout=60, env=None, cwd=None, input=None):
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                  env={**os.environ, **(env or {})})

    ctx = Context(IO(), {}, None, tmp_path, tmp_path / "state", "execute", {})
    status, detail = openshell_start(ctx, {"params": {"target": "demo-agent"}})
    assert status == "executed" and "sekret" not in detail
    lines = log.read_text().splitlines()
    assert lines[0].startswith("gateway add https://gateway.example") and "--oidc-audience api" in lines[0]
    assert "sandbox get demo-agent" in lines[1] and "--gateway-insecure" in lines[1]
    assert lines[2].startswith("sandbox start demo-agent")
    monkeypatch.setenv("CLI_PHASE", "Ready")
    # The cached token is used. A client secret must not fall through to a browser login.
    status, detail = openshell_start(ctx, {"params": {"target": "demo-agent"}})
    assert status == "refused" and "Ready" in detail
    text = log.read_text()
    assert "gateway login" not in text
    assert text.splitlines()[-1].startswith("sandbox get")


def test_the_lifecycle_script_refuses_a_start_while_provisioning_and_stops_only_when_ready(tmp_path, monkeypatch):
    import os
    import subprocess
    secret = tmp_path / "secret"
    secret.write_text("sekret\n")
    cli = _cli(tmp_path, "Provisioning")
    script = Path(__file__).resolve().parents[1] / "templates" / "openshell" / "sandbox-lifecycle.sh"
    env = {**os.environ, "OPENSHELL_CLI": str(cli), "OPENSHELL_WORKSPACE": "lab", "OPENSHELL_GATEWAY": "gw",
           "OPENSHELL_GATEWAY_ENDPOINT": "https://gateway.example", "OPENSHELL_OIDC_ISSUER": "https://issuer.example",
           "OPENSHELL_OIDC_CLIENT_ID": "client", "OPENSHELL_OIDC_CLIENT_SECRET": "sekret",
           "XDG_CONFIG_HOME": str(tmp_path / "home"), "CLI_LOG": str(tmp_path / "log"), "CLI_PHASE": "Provisioning"}
    proc = subprocess.run(["sh", str(script), "start", "demo-agent"], capture_output=True, text=True, env=env)
    assert proc.returncode == 3 and "provisioning" in proc.stderr
    env["CLI_PHASE"] = "Ready"
    # The failed start's get wrote the gateway metadata, so stop logs in and then stops.
    proc = subprocess.run(["sh", str(script), "stop", "demo-agent"], capture_output=True, text=True, env=env)
    assert proc.returncode == 0 and "sandbox stop demo-agent" in (tmp_path / "log").read_text().splitlines()[-1]


def test_an_expired_client_token_is_replaced_without_a_browser_login(tmp_path):
    import os
    import subprocess
    cli = _cli(tmp_path, "Stopped")
    home = tmp_path / "home"
    meta = home / "openshell" / "gateways" / "gw"
    meta.mkdir(parents=True)
    (meta / "metadata.json").write_text("{}")
    script = Path(__file__).resolve().parents[1] / "templates" / "openshell" / "sandbox-lifecycle.sh"
    env = {**os.environ, "OPENSHELL_CLI": str(cli), "OPENSHELL_WORKSPACE": "lab", "OPENSHELL_GATEWAY": "gw",
           "OPENSHELL_GATEWAY_ENDPOINT": "https://gateway.example", "OPENSHELL_OIDC_ISSUER": "https://issuer.example",
           "OPENSHELL_OIDC_CLIENT_ID": "client", "OPENSHELL_OIDC_CLIENT_SECRET": "sekret",
           "XDG_CONFIG_HOME": str(home), "CLI_LOG": str(tmp_path / "log"), "CLI_PHASE": "Stopped",
           "CLI_GET_NEEDS_ADD": "1"}
    proc = subprocess.run(["sh", str(script), "get", "demo-agent"], capture_output=True, text=True, env=env)
    text = (tmp_path / "log").read_text()
    assert proc.returncode == 0 and "Phase: Stopped" in proc.stdout
    assert "gateway add" in text and "gateway login" not in text


def test_holmes_ensure_leaves_a_healthy_sandbox_running(tmp_path):
    import os
    import subprocess
    cli = _cli(tmp_path, "Ready")
    home = tmp_path / "home"
    home.mkdir()
    script = Path(__file__).resolve().parents[1] / "templates" / "openshell" / "holmes-ensure.sh"
    env = {**os.environ, "OPENSHELL_CLI": str(cli), "OPENSHELL_WORKSPACE": "lab", "OPENSHELL_GATEWAY": "gw",
           "OPENSHELL_GATEWAY_ENDPOINT": "https://gateway.example", "OPENSHELL_OIDC_ISSUER": "https://issuer.example",
           "OPENSHELL_OIDC_CLIENT_ID": "client", "OPENSHELL_OIDC_CLIENT_SECRET": "sekret",
           "XDG_CONFIG_HOME": str(home), "CLI_LOG": str(tmp_path / "log"), "CLI_PHASE": "Ready",
           "HOLMES_SANDBOX": "holmesgpt"}
    proc = subprocess.run(["sh", str(script)], capture_output=True, text=True, env=env)
    text = (tmp_path / "log").read_text()
    assert proc.returncode == 0 and "holmes healthy" in proc.stdout
    assert "sandbox stop" not in text and "gateway login" not in text


def test_openshell_start_dry_run_does_not_call_the_gateway(monkeypatch):
    from sre_core.executors import openshell_start
    monkeypatch.setenv("SANDBOX_RESTART_TARGETS", "demo-agent")
    monkeypatch.setenv("OPENSHELL_CLI", "/bin/openshell")
    monkeypatch.setenv("OPENSHELL_WORKSPACE", "lab")
    monkeypatch.setenv("OPENSHELL_GATEWAY", "gw")
    status, detail = openshell_start(Context(None, {}, None, Path("."), Path("."), "dry-run", {}),
                                      {"params": {"target": "demo-agent"}})
    assert status == "dry-run" and "demo-agent" in detail and "lab" in detail


def test_resume_refuses_a_sandbox_outside_the_allowlist(monkeypatch):
    monkeypatch.setenv("SANDBOX_NAMESPACE", "apps")
    monkeypatch.setenv("SANDBOX_RESTART_TARGETS", "demo-agent")
    status, _ = sandbox_resume(Context(None, {}, None, Path("."), Path("."), "execute", {}),
                               {"params": {"target": "holmesgpt"}})
    assert status == "refused"
