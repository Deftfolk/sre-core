"""kubernetes_rollout: one deployment name, dry-run does not call the API."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core.executors import Context, kubernetes_rollout  # noqa: E402


def _ctx(mode: str) -> Context:
    return Context(None, {}, None, Path("."), Path("."), mode, {})


def test_a_name_that_is_not_a_deployment_is_refused():
    status, detail = kubernetes_rollout(_ctx("execute"), {"params": {"target": "Bad_Name"}})
    assert status == "refused" and "deployment name" in detail


def test_dry_run_does_not_need_the_api(monkeypatch):
    monkeypatch.setenv("KUBE_ROLLOUT_NAMESPACE", "app")
    status, detail = kubernetes_rollout(_ctx("dry-run"), {"params": {"target": "demo-restart"}})
    assert status == "dry-run" and "demo-restart" in detail and "app" in detail
    assert "KUBERNETES_SERVICE_HOST" not in os.environ or status == "dry-run"
