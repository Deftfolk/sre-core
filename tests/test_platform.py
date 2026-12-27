"""The OpenShell platform view: only the pack's sandboxes, read from the cluster."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import pack  # noqa: E402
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
