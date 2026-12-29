"""The eval's Prometheus (sre_core.eval_prometheus): a case's frozen series backfilled into a temporary, pinned,
network-less Prometheus; pinned answers; rules with the case's alert firing; product toolsets redirected to the
fixtures observer in the eval rendering only."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import eval_prometheus as ep  # noqa: E402
from sre_core import eval_runner as er  # noqa: E402
from sre_core import evals, render  # noqa: E402
from sre_core import pack as packs  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2027, 1, 4, 15, 0, tzinfo=UTC)
V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"
IMAGE = json.loads((ROOT / "images.json").read_text())["prometheus"]


def _case(**fx):
    return {"name": "disk", "alert": {"labels": {"alertname": "BackupStale"}, "startsAt": "2026-12-21T15:00:00Z",
                                      "annotations": {"summary": "since 2026-12-21T14:30:00Z"}},
            "expect": {"root_cause": ["disk"]}, "fixtures": {"logs": {"a": "failed at 2026-12-21T14:59:00Z"}, **fx}}


def test_a_case_with_series_moves_to_the_run_and_one_without_stays_as_written():
    case = _case(prometheus={"backup_last_success_timestamp_seconds": [{"labels": {"job": "x"}, "value": 100.0}],
                             "up": [{"labels": {"job": "x"}, "history": [["now-2h", 0], ["now-1h", 1]]}]})
    out = ep.anchored(case, NOW)
    delta = (NOW - dt.datetime(2026, 12, 21, 15, tzinfo=UTC)).total_seconds()
    assert out["alert"]["startsAt"] == "2027-01-04T15:00:00Z"
    assert out["alert"]["annotations"]["summary"] == "since 2027-01-04T14:30:00Z"
    assert out["fixtures"]["logs"]["a"] == "failed at 2027-01-04T14:59:00Z"
    assert out["fixtures"]["prometheus"]["backup_last_success_timestamp_seconds"][0]["value"] == 100.0 + delta
    assert out["fixtures"]["prometheus"]["up"][0]["history"][0][0] == "2027-01-04T13:00:00+00:00"
    assert case["alert"]["startsAt"] == "2026-12-21T15:00:00Z"                     # the input is not changed
    plain = _case()
    assert ep.anchored(plain, NOW) is plain                                        # the core's cases: untouched


def test_series_become_samples_a_scrape_would_have_recorded():
    now = NOW.timestamp()
    data = ep.series({"prometheus": {"up": [{"labels": {"job": "a"}, "value": 1}],
                                     "gone": [{"labels": {}, "history": [[now - 3600, 5], [now - 600, None]]}]}}, now)
    text, hours = ep.openmetrics(data, now)
    lines = text.splitlines()
    assert lines[-1] == "# EOF" and hours >= 2
    assert any(ln.startswith('up{job="a"} 1 ') for ln in lines)
    gone = [int(ln.split()[-1]) for ln in lines if ln.startswith("gone ")]
    assert gone and max(gone) < now - 600 and min(gone) >= now - 3600              # absent after it went away
    with pytest.raises(ValueError):
        ep.series({"prometheus": {"bad-name": [{"value": 1}]}}, now)


def test_pinned_queries_answer_as_pinned_vector_and_matrix():
    pinned = {"sum(rate(x[5m]))": [{"labels": {"job": "a"}, "value": 0.5}]}
    v = ep.pinned_answer(pinned, "/api/v1/query", {"query": "sum( rate(x[5m]) )", "time": "100"}, 0)
    assert v["data"]["result"] == [{"metric": {"job": "a"}, "value": [100.0, "0.5"]}]
    m = ep.pinned_answer(pinned, "/api/v1/query_range", {"query": "sum(rate(x[5m]))", "start": "0", "end": "60",
                                                         "step": "30"}, 0)
    assert [p[0] for p in m["data"]["result"][0]["values"]] == [0.0, 30.0, 60.0]
    assert ep.pinned_answer(pinned, "/api/v1/query", {"query": "other"}, 0) is None


def test_rules_answer_with_the_cases_alert_firing():
    groups = [{"name": "g", "file": "/etc/prometheus/rules/core.json",
               "rules": [{"alert": "BackupStale", "expr": "x > 1", "for": "10m"}, {"record": "r", "expr": "y"}]}]
    [g] = ep.rule_groups(groups, "BackupStale")
    assert g["rules"][0]["state"] == "firing" and g["rules"][0]["duration"] == 600
    assert g["rules"][1]["type"] == "recording"
    assert ep.rule_groups(groups, "Other")[0]["rules"][0]["state"] == "inactive"


def _proc(code=0, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


def test_queries_go_into_the_cases_prometheus_through_podman_exec(tmp_path):
    calls = []
    (tmp_path / ep.CONTAINER_FILE).write_text("sre-eval-prometheus-1\n")
    reply = {"status": "success", "data": {"resultType": "vector", "result": []}}
    podman = lambda argv: calls.append(argv) or _proc(out=json.dumps(reply))  # noqa: E731
    assert ep.answer(tmp_path, "/api/v1/query", {"query": "up == 0"}, 0, [], podman) == reply
    argv = calls[-1]
    assert argv[:4] == ["podman", "exec", "sre-eval-prometheus-1", "wget"]
    assert argv[argv.index("--post-data") + 1] == "query=up+%3D%3D+0"
    ep.answer(tmp_path, "/api/v1/label/job/values", {}, 0, [], podman)
    assert calls[-1][-1] == "http://127.0.0.1:9090/api/v1/label/job/values"
    assert ep.answer(tmp_path, "/api/v1/query", {"query": "bad("}, 0, [], lambda a: _proc(1))["status"] == "error"
    (tmp_path / ep.CONTAINER_FILE).unlink()                                 # a case without series: empty answers
    assert ep.answer(tmp_path, "/api/v1/query", {"query": "up"}, 0, [], podman)["data"]["result"] == []
    alerts = [{"labels": {"alertname": "A"}, "startsAt": "t"}]
    assert ep.answer(tmp_path, "/api/v1/alerts", {}, 0, alerts, podman)["data"]["alerts"][0]["state"] == "firing"


def test_the_prometheus_is_pinned_and_has_no_network():
    calls = []
    ep.start("p", IMAGE, "# EOF\n", 2, lambda argv: calls.append(argv) or _proc())
    create = calls[0]
    assert create[:2] == ["podman", "create"] and create[create.index("--network") + 1] == "none"
    assert IMAGE in create and "@sha256:" in IMAGE
    with pytest.raises(ValueError):
        ep.start("p", "docker.io/prom/prometheus:latest", "# EOF\n", 2, lambda argv: _proc())


def test_the_cases_prometheus_is_removed_also_when_the_case_fails(monkeypatch):
    calls = []
    deps = SimpleNamespace(podman=lambda argv: calls.append(argv) or _proc(), clock=lambda: 0, sleep=lambda s: None)
    case = ep.anchored(_case(prometheus={"up": [{"labels": {"job": "a"}, "value": 1}]}), NOW)
    with pytest.raises(RuntimeError, match="boom"):
        with er.case_prometheus(case, [], "sre-eval-prometheus-7", deps) as extra:
            assert extra[ep.CONTAINER_FILE] == "sre-eval-prometheus-7"
            raise RuntimeError("boom")
    assert calls[-1] == ["podman", "rm", "-f", "-t", "0", "sre-eval-prometheus-7"]
    calls.clear()
    with er.case_prometheus(_case(), [], "x", deps) as extra:                 # no series: no container at all
        assert ep.CONTAINER_FILE not in extra and json.loads(extra[ep.RULES_FILE]) == []
    assert calls == []


def test_series_keys_are_not_observer_routes():
    files = evals.fixture_files(_case(prometheus={"up": []}, prometheus_queries={"q": []}))
    assert not any(f.startswith("prometheus") for f in files)


def test_only_the_eval_rendering_redirects_a_product_toolsets_data_sources(tmp_path):
    shutil.copytree(V2, tmp_path / "p")
    pj = tmp_path / "p" / "pack.json"
    data = json.loads(pj.read_text())
    data["sandbox"]["egress"].append({"host": "host.containers.internal", "port": 8090,
                                      "rules": [{"method": "GET", "path": "/v1/**"}]})
    (tmp_path / "p" / "toolsets" / "deftfolk.yaml").write_text(
        "toolsets:\n  app/readonly:\n    description: app\n    tools:\n      - name: app_status\n"
        "        description: status\n        command: curl -sf http://host.containers.internal:8090/v1/status\n")
    pj.write_text(json.dumps(data))
    pack = packs.load(pj)
    prod = render.render(pack, tmp_path / "p")
    ev = render.render(pack, tmp_path / "p", "http://host.containers.internal:41234")
    assert "http://host.containers.internal:8090/v1/status" in prod["holmes/toolsets/deftfolk.yaml"]
    assert "http://host.containers.internal:41234/v1/status" in ev["holmes/toolsets/deftfolk.yaml"]
    assert "prometheus_url: http://host.containers.internal:41234" in ev["holmes/config.yaml"]
    assert render.gate_sha(pack, tmp_path / "p") == render.gate_sha(pack, tmp_path / "p")   # production checksum


def test_the_fixtures_observer_answers_prometheus_and_production_refuses_post(tmp_path, monkeypatch):
    from sre_core.observer import config, server
    (tmp_path / ep.RULES_FILE).write_text("[]")
    monkeypatch.setattr(config, "FIXTURES", tmp_path)
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/query", data=b"query=up")) as r:
            assert json.loads(r.read())["data"]["result"] == []
        with urllib.request.urlopen(f"{base}/api/v1/rules") as r:
            assert json.loads(r.read())["data"]["groups"] == []
        monkeypatch.setattr(config, "FIXTURES", None)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/query", data=b"query=up"))
        assert e.value.code == 405
    finally:
        srv.shutdown()


@pytest.mark.skipif(not (shutil.which("podman") and os.environ.get("SRE_EVAL_PODMAN")),
                    reason="needs podman and SRE_EVAL_PODMAN=1 (pulls the pinned Prometheus)")
def test_a_real_backfill_answers_promql():
    run = lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=300)  # noqa: E731
    now = dt.datetime.now(UTC).timestamp()
    text, hours = ep.openmetrics(ep.series({"prometheus": {
        "disk_free_bytes": [{"labels": {"job": "a"}, "history": [[now - 7200, 50], [now - 1800, 0]]}]}}, now), now)
    name = f"sre-eval-prometheus-test-{os.getpid()}"
    try:
        ep.start(name, IMAGE, text, hours, run)
        for _ in range(120):
            if ep.ready(name, run):
                break
        d = Path(os.environ.get("TMPDIR", "/tmp")) / name
        d.mkdir(exist_ok=True)
        (d / ep.CONTAINER_FILE).write_text(name)
        now_v = ep.answer(d, "/api/v1/query", {"query": "disk_free_bytes == 0"}, now, [], run)
        assert now_v["status"] == "success" and len(now_v["data"]["result"]) == 1
        past = ep.answer(d, "/api/v1/query", {"query": "disk_free_bytes", "time": str(now - 3600)}, now, [], run)
        assert past["data"]["result"][0]["value"][1] == "50"
    finally:
        ep.stop(name, run)


def test_a_case_can_require_findings_forbid_a_conclusion_and_order_priorities():
    answer = ("## Summary\nThe orb worker was OOM-killed; disk is not full.\n"
              "## What to fix first\n1. orb-worker memory limit\n2. the backup disk\n"
              "## Evidence\ndisk full warnings in an old log\n## Could not verify\nnothing")
    ok, why = evals.grade(answer, ["ops_logs"], 1, {
        "root_cause": ["OOM"], "require": [["memory limit", "mem limit"]], "not_root_cause": ["disk (is )?full"],
        "first": {"among": {"orb": "orb-worker", "disk": "backup disk"}, "expected": "orb"},
        "conclusion": ["summary", "what to fix first"]})
    assert ok, why
    _, why = evals.grade(answer, ["ops_logs"], 1, {
        "root_cause": ["OOM"], "first": {"among": {"orb": "orb-worker", "disk": "backup disk"}, "expected": "disk"},
        "conclusion": ["what to fix first"]})
    assert why == ["root cause not asserted", "first priority is not disk"]      # OOM is outside that section
    _, why = evals.grade("## Summary\nThe disk is full.", ["x"], 1, {"root_cause": ["disk"],
                                                                      "not_root_cause": ["disk is full"]})
    assert why == ["wrong conclusion asserted: disk is full"]
    draft = "steps I took: logs\n## Defect\norb-worker OOM at startup.\n## Evidence\nexit 137"   # preamble = step log
    assert evals.grade(draft, ["x"], 1, {"root_cause": ["OOM"], "conclusion_whole": True})[0]
    assert not evals.grade(draft, ["x"], 1, {"root_cause": ["exit 137"], "conclusion_whole": True})[0]
