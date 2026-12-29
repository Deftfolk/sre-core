"""The observer's Kubernetes view: one namespace, the pack's workloads, env values never returned."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import pack  # noqa: E402
from sre_core.observer import config, kube, metrics, server  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json"

WORKER = {
    "metadata": {"name": "demo-worker-abc", "namespace": "app"},
    "spec": {"containers": [{"name": "worker", "image": "ubi",
                             "env": [{"name": "DEMO_API_URL", "value": "https://secret.example/token"}]}],
             "volumes": [{"name": "data"}, {"name": "creds", "secret": {"secretName": "creds"}}]},
    "status": {"containerStatuses": [{
        "name": "worker", "restartCount": 4,
        "state": {"waiting": {"reason": "CrashLoopBackOff"}},
        "lastState": {"terminated": {"exitCode": 1, "reason": "Error"}}}]},
}
WEB = {
    "metadata": {"name": "demo-web-xyz", "namespace": "app", "labels": {"app": "demo-web"}},
    "spec": {"containers": [{"name": "web", "image": "ubi"}, {"name": "proxy", "image": "ubi"}]},
    "status": {"containerStatuses": [
        {"name": "web", "restartCount": 0, "state": {"running": {}}},
        {"name": "proxy", "restartCount": 0, "state": {"running": {}}},
    ]},
}
OTHER = {
    "metadata": {"name": "payments-0", "namespace": "app"},
    "spec": {"containers": [{"name": "pay", "image": "ubi"}]},
    "status": {"containerStatuses": [{"name": "pay", "restartCount": 0, "state": {"running": {}}}]},
}


@pytest.fixture
def api(tmp_path, monkeypatch):
    config.configure(pack.load(V2), token_file=tmp_path / "token", state_root=tmp_path)
    config.NAMESPACES = ("app",)
    config.PODS = frozenset({"demo-worker", "demo-web"})
    calls = []

    def fake(path: str):
        calls.append(path)
        if path == "/api/v1/namespaces/app/pods":
            return {"items": [WORKER, WEB, OTHER]}
        if path.startswith("/api/v1/namespaces/app/pods/demo-worker-abc/log"):
            if "previous=true" in path:
                return "demo-worker: required setting is missing token=hunter2hunter2\n"
            return "still down\n"
        if path.startswith("/apis/metrics.k8s.io/"):
            raise kube.UsageError("kubernetes API HTTP 403")
        if path == "/api/v1/namespaces/app/events":
            return {"items": [
                {"involvedObject": {"name": "demo-worker-abc"}, "reason": "BackOff", "type": "Warning",
                 "count": 3, "message": "back-off restarting failed container"},
                {"involvedObject": {"name": "payments-0"}, "reason": "Failed", "type": "Warning",
                 "count": 1, "message": "secret payments-token leaked"},
            ]}
        raise AssertionError(path)

    monkeypatch.setattr(kube, "_get", fake)
    return calls


def test_only_the_packs_workloads_in_that_namespace_are_visible(api):
    rows = {r["Name"]: r for r in json.loads(kube.cmd_ps())}
    assert set(rows) == {"demo-worker-abc", "demo-web-xyz.web", "demo-web-xyz.proxy"}
    assert rows["demo-worker-abc"]["PodName"] == "demo-worker"
    assert rows["demo-worker-abc"]["Status"] == "CrashLoopBackOff"
    assert rows["demo-worker-abc"]["Restarts"] == 4
    assert "payments" not in json.dumps(rows)
    assert api == ["/api/v1/namespaces/app/pods"]


def test_inspect_redacts_env_and_secret_volumes(api):
    body = kube.cmd_inspect("demo-worker-abc")
    assert "secret.example" not in body
    assert "DEMO_API_URL=[REDACTED]" in body
    assert "[REDACTED secret mount]" in body
    parsed = json.loads(body)[0]
    assert parsed["State"]["OOMKilled"] is False
    assert parsed["State"]["ExitCode"] == 1
    assert parsed["State"]["Ready"] is False


def test_logs_include_the_previous_container_and_redact_it(api):
    text = kube.cmd_logs("demo-worker-abc", "20", "30m")
    assert "still down" in text and "previous container" in text and "required setting" in text
    assert "hunter2" not in text
    assert any("sinceSeconds=1800" in c for c in api)


def test_events_keep_other_projects_out(api):
    rows = json.loads(kube.cmd_events())
    assert [r["object"] for r in rows] == ["demo-worker-abc"]
    assert "payments" not in json.dumps(rows)
    code, body = server.route("/v1/events", {})
    assert code == 200 and "BackOff" in body


def test_a_metrics_denial_returns_no_stats(api):
    assert json.loads(kube.cmd_stats()) == []


def test_the_http_view_and_metrics_use_kubernetes_when_namespaces_are_set(api):
    code, body = server.route("/v1/ps", {})
    assert code == 200 and "demo-worker-abc" in body
    text = metrics.render()
    assert "deftfolk_container_restarts_total" in text
    assert 'pod="demo-worker"' in text and "deftfolk_container_running" in text
    assert "observer_launchctl_up" not in text          # no launchd in a cluster: not applicable, not down
    assert "deftfolk_host_job_last_success" in text
    with pytest.raises(kube.UsageError):
        kube.cmd_logs("payments-0")
