"""The read-only observer (docs/PLAN.md B1), configured only from a product pack. Fakes for podman/launchctl."""

from __future__ import annotations

import json
import shutil
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import pack  # noqa: E402
from sre_core.observer import config, metrics, podman, server  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json"
ROWS = [
    {"Names": ["deftfolk-searxng"], "PodName": "deftfolk", "State": "running", "Restarts": 2, "ExitCode": 0},
    {"Names": ["deftfolk-infra"], "PodName": "deftfolk", "State": "running"},
    {"Names": ["other-app"], "PodName": "someone-else", "State": "running"},
]


@pytest.fixture(autouse=True)
def configured(tmp_path, monkeypatch):
    config.configure(pack.load(V2), token_file=tmp_path / "token", state_root=tmp_path)
    monkeypatch.setattr(podman, "_run", lambda argv: json.dumps(ROWS) if "ps" in argv else "")
    yield tmp_path


def test_only_the_packs_pods_are_visible_and_infra_containers_are_hidden():
    names = [r["Name"] for r in json.loads(podman.cmd_ps())]
    assert names == ["deftfolk-searxng"]
    assert config.PODS == {"deftfolk", "deftfolk-sre"} and config.PORT == 19702


def test_redaction_applies_the_core_rules_and_the_packs_own_patterns():
    text = "GITHUB_TOKEN=ghp_abcdefghijklmnop Bearer abc.def.ghijkl account DF-123456 key sk-" + "x" * 24
    out = podman.redact(text)
    assert "ghp_" not in out and "abc.def" not in out and "DF-123456" not in out and "x" * 24 not in out
    assert "[REDACTED ACCOUNT]" in out                                  # the pack's replacement text


def test_metric_names_take_the_packs_prefix_and_labels_its_namespace():
    assert metrics._named("__P__container_running 1") == "deftfolk_container_running 1"
    assert metrics.label_re().match("com.deftfolk.sre-actuator") and not metrics.label_re().match("com.apple.x")
    beat = metrics.self_heartbeat(True, now=1797800000.0)
    assert all("__P__" not in ln for ln in beat) and any(ln.startswith("deftfolk_host_job_last_success") for ln in beat)
    assert 'label="com.deftfolk.ops-observer"' in "\n".join(beat)


def test_host_job_textfiles_keep_only_the_products_well_formed_families(configured):
    tf = configured / "observer" / "textfile"
    tf.mkdir(parents=True)
    (tf / "drill.prom").write_text("# HELP deftfolk_drill_ok ok\n# TYPE deftfolk_drill_ok gauge\ndeftfolk_drill_ok 1\n"
                                   "other_metric 5\ndeftfolk_bad{x=\"a\nb\"} 1\n")
    lines = metrics.textfile_lines()
    assert "deftfolk_drill_ok 1" in lines and not any("other_metric" in ln for ln in lines)


def test_deploy_history_and_test_report_come_from_the_packs_paths(configured):
    assert server.route("/v1/deploy/history", {}) == (200, "no deploy history\n")
    (configured / "deploy").mkdir()
    (configured / "deploy" / "history.log").write_text("\n".join(f"line {i}" for i in range(60)))
    code, body = server.route("/v1/deploy/history", {})
    assert code == 200 and body.splitlines()[0] == "line 20" and len(body.splitlines()) == 40


def test_fixtures_mode_serves_canned_answers_and_never_the_host(configured, monkeypatch):
    fx = configured / "fx"
    fx.mkdir()
    (fx / "logs__deftfolk-searxng.txt").write_text("searxng crashed token=hunter2\n")
    monkeypatch.setattr(config, "FIXTURES", fx)
    monkeypatch.setattr(podman, "_run", lambda argv: pytest.fail("the live host was read in fixtures mode"))
    code, body = server.route("/v1/logs/deftfolk-searxng", {})
    assert code == 200 and "crashed" in body and "hunter2" not in body
    assert server.route("/v1/ps", {})[0] == 404


def test_unknown_paths_and_bad_names_never_leak_a_traceback():
    assert server.route("/v1/nope", {})[0] == 404
    code, body = server.route("/v1/logs/not-ours", {})
    assert code == 400 and "Traceback" not in body


def test_the_http_layer_needs_the_token_for_v1_and_is_read_only():
    token = "t" * 40
    server.Handler.token = token
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert urllib.request.urlopen(f"{base}/healthz", timeout=5).read() == b"ok\n"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{base}/v1/ps", timeout=5)
        assert e.value.code == 401
        req = urllib.request.Request(f"{base}/v1/ps", headers={"Authorization": f"Bearer {token}"})
        assert json.loads(urllib.request.urlopen(req, timeout=5).read())[0]["Name"] == "deftfolk-searxng"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(f"{base}/v1/ps", data=b"x", method="POST"), timeout=5)
        assert e.value.code == 405
    finally:
        httpd.shutdown()


def test_a_products_collector_is_served_read_only_and_redacted(tmp_path):
    pack_dir = tmp_path / "pack"
    shutil.copytree(V2.parent, pack_dir)
    (pack_dir / "plugins.py").write_text(
        "def register(r):\n    r.collector('deftfolk', lambda: {'stop_switch': {'on': True}, 'token': 'token=hunter2'})\n")
    d = json.loads((pack_dir / "pack.json").read_text())
    d["observer"]["plugins"] = "plugins.py"
    (pack_dir / "pack.json").write_text(json.dumps(d))
    config.configure(pack.load(pack_dir / "pack.json"), token_file=tmp_path / "t", state_root=tmp_path, pack_dir=pack_dir)
    code, body = server.route("/v1/deftfolk", {})
    assert code == 200 and '"on": true' in body and "hunter2" not in body
    assert server.route("/v1/other", {})[0] == 404


def test_a_products_gauges_are_exported_with_its_prefix(monkeypatch):
    monkeypatch.setattr(config, "PRODUCT_METRICS", {"stop_switch_on": (lambda: 1, "1 while the owner's stop switch is on"),
                                                     "broken": (lambda: 1 / 0, "x")})
    monkeypatch.setattr(metrics, "container_rows", lambda: [])
    monkeypatch.setattr(metrics, "memory_by_name", lambda names: {})
    monkeypatch.setattr(metrics, "launchd_jobs", lambda: {})
    monkeypatch.setattr(metrics, "power_source", lambda text=None: None)
    monkeypatch.setattr(metrics.openshell_ro, "metrics_lines", lambda: [], raising=False)
    text = metrics.render(())
    assert "deftfolk_stop_switch_on 1" in text and "broken" not in text


def test_in_a_container_there_is_no_launchd_and_nothing_about_host_jobs_is_reported(monkeypatch):
    # the observer in the agent's Podman pod (3.3): no launchctl, no pmset; not applicable, never "down"
    monkeypatch.setattr(metrics.shutil, "which", lambda name: None)
    monkeypatch.setattr(metrics, "launchd_jobs", lambda: (_ for _ in ()).throw(AssertionError("launchctl was run")))
    monkeypatch.setattr(metrics, "memory_by_name", lambda names: {})
    monkeypatch.setattr(metrics, "power_source", lambda text=None: None)
    text = metrics.render(("com.deftfolk.ops-observer",))
    assert "observer_launchctl_up" not in text and "host_job_loaded" not in text and "host_job_running" not in text
    assert "deftfolk_observer_podman_up 1" in text
    # its own heartbeat stays (HostJobStale catches a stuck observer), and it succeeds on podman alone
    beat = [l for l in text.splitlines() if l.startswith("deftfolk_host_job_last_success_timestamp_seconds")]
    assert beat and not beat[0].endswith(" 0")


def test_the_kubernetes_view_can_read_another_api_than_its_own_cluster(monkeypatch, tmp_path):
    # the observer in a Podman pod reads the bundled OpenShell gateway's k3s (SRE_KUBE_API, token and CA files)
    import importlib
    from sre_core.observer import kube
    (tmp_path / "token").write_text("t0k3n\n")
    monkeypatch.setenv("SRE_KUBE_API", "https://192.0.2.1:19871/")
    monkeypatch.setenv("SRE_KUBE_TOKEN_FILE", str(tmp_path / "token"))
    monkeypatch.setenv("SRE_KUBE_CA_FILE", str(tmp_path / "ca.crt"))
    kube = importlib.reload(kube)
    try:
        assert kube._api() == "https://192.0.2.1:19871" and kube._TOKEN == tmp_path / "token"
    finally:
        monkeypatch.delenv("SRE_KUBE_API"); monkeypatch.delenv("SRE_KUBE_TOKEN_FILE"); monkeypatch.delenv("SRE_KUBE_CA_FILE")
        importlib.reload(kube)


def test_monitoring_reads_send_the_bearer_token_else_the_basic_auth_file_else_nothing(tmp_path, monkeypatch):
    from sre_core.observer import signals
    monkeypatch.setattr(signals, "_TOKEN", tmp_path / "absent-token")
    monkeypatch.delenv("ALERTMANAGER_BASIC_AUTH_FILE", raising=False)
    assert signals._authorization() == ""                       # Podman, no auth: no header
    f = tmp_path / "basic"
    f.write_text("am:pw\n")
    monkeypatch.setenv("ALERTMANAGER_BASIC_AUTH_FILE", str(f))
    assert signals._authorization() == "Basic YW06cHc="
    tok = tmp_path / "token"
    tok.write_text("sa-token")
    monkeypatch.setattr(signals, "_TOKEN", tok)
    assert signals._authorization() == "Bearer sa-token"        # Kubernetes: the service account


def test_the_state_root_comes_from_the_install_in_a_container(tmp_path, monkeypatch):
    from sre_core import pack as packs
    from sre_core.observer import config
    from pathlib import Path
    monkeypatch.setenv("SRE_STATE_ROOT", str(tmp_path))
    fixture = Path(__file__).parent / "fixtures" / "deftfolk-v2" / "pack.json"
    config.configure(packs.load(fixture, files=False), token_file=tmp_path / "t")
    assert config.STATE_ROOT == tmp_path and str(config.TEXTFILE_DIR).startswith(str(tmp_path))


def test_a_frozen_history_record_cannot_name_a_path_outside_its_temp_dir(tmp_path):
    hf = tmp_path / "history.json"
    hf.write_text(json.dumps({"investigations": [{"at": "2026-12-01T10:00:00+00:00", "kind": "../../x"}]}))
    code, body = server._frozen_history(hf, ["v1", "investigations"], {})
    assert code == 400 and "bad investigation record 0" in body
    hf.write_text(json.dumps({"investigations": [{"at": "2026-12-01T10:00:00+00:00", "kind": "incident"}]}))
    assert server._frozen_history(hf, ["v1", "investigations"], {})[0] == 200
