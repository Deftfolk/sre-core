"""HolmesGPT's incident memory: the bridge serves history/state.json and investigations/ read-only, behind the
observer's token; the core toolset reaches it like the observer; the eval serves it from fixtures."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"
os.environ.setdefault("SRE_PACK_FILE", str(V2 / "pack.json"))

from sre_core import pack as packs, render  # noqa: E402
from sre_core.bridge.lib import config as cfg, history, httpd  # noqa: E402
from sre_core.observer import server  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2027, 1, 4, 15, 0, tzinfo=UTC)
TOKEN = "t" * 40


def _record(data: Path, at: dt.datetime, kind: str, key: str, answer: str, ok: bool = True, tools=("ops_logs",)):
    d = data / "investigations" / at.date().isoformat()
    d.mkdir(parents=True, exist_ok=True)
    prompt = '<<<ALERT_DATA\n{"labels": {"alertname": "WorkerDown", "container": "app-worker"}}\nALERT_DATA>>>'
    (d / f"{at:%H%M%S}-{kind}-{key}.json").write_text(json.dumps(
        {"kind": kind, "key": key, "at": at.isoformat(), "model": "m", "seconds": 40, "ok": ok, "prompt": prompt,
         "answer": answer, "tool_calls": [{"tool": t} for t in tools]}))


@pytest.fixture
def data(tmp_path):
    (tmp_path / "history").mkdir()
    (tmp_path / "history" / "state.json").write_text(json.dumps({"alerts": {
        "abc123": {"alertname": "WorkerDown", "status": "resolved", "issue": 7,
                   "opened_at": "2027-01-03T10:00:00+00:00", "resolved_at": "2027-01-03T11:30:00+00:00"},
        "def456": {"alertname": "DiskFull", "status": "firing", "opened_at": "2027-01-04T14:00:00+00:00"}}}))
    _record(tmp_path, dt.datetime(2027, 1, 1, 9, tzinfo=UTC), "incident", "WorkerDown-abc123", "Summary: OOM killed")
    _record(tmp_path, dt.datetime(2027, 1, 3, 10, 2, tzinfo=UTC), "incident", "WorkerDown-abc123",
            "## Summary\nThe worker was OOM-killed again.")
    _record(tmp_path, dt.datetime(2027, 1, 4, 14, 1, tzinfo=UTC), "incident", "DiskFull-def456", "Disk is full", ok=False)
    (tmp_path / "conversations").mkdir()
    (tmp_path / "conversations" / "secret.json").write_text('{"answer": "PRIVATE CHAT"}')
    return tmp_path


def test_list_alert_and_recent_answer_from_history_and_investigations_only(data):
    code, text = history.answer("/v1/incidents", {"days": "7"}, data, NOW)
    assert code == 200 and "WorkerDown | container=app-worker | #7 | resolved" in text
    assert "DiskFull" in text and "open 1" in text and "median time to resolve" in text
    code, text = history.answer("/v1/incidents/WorkerDown", {}, data, NOW)
    assert code == 200 and "2 occurrence(s)" in text and "OOM-killed again" in text and "currently firing: no" in text
    code, text = history.answer("/v1/investigations", {"count": "2"}, data, NOW)
    assert code == 200 and text.index("DiskFull-def456") < text.index("WorkerDown-abc123") and "outcome=ungrounded" in text
    for code, text in (history.answer(p, q, data, NOW) for p, q in (("/v1/incidents", {"days": "90"}),
                                                                  ("/v1/investigations", {"count": "20"}))):
        assert "PRIVATE CHAT" not in text                           # conversations/ is never read


def test_arguments_are_validated_and_output_is_bounded(data, monkeypatch):
    assert history.answer("/v1/incidents/bad name!", {}, data, NOW)[0] == 400
    assert history.answer("/v1/incidents", {"days": "x"}, data, NOW)[0] == 400
    assert history.answer("/v1/incidents/a/b", {}, data, NOW)[0] == 404
    assert history.answer("/v1/other", {}, data, NOW)[0] == 404
    monkeypatch.setattr(history, "MAX_CHARS", 120)
    code, text = history.answer("/v1/incidents", {"days": "7"}, data, NOW)
    assert code == 200 and text.rstrip().endswith("(truncated at 120 characters)")


def _get(url, token=None):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_the_bridge_serves_it_only_with_the_observers_token(data, tmp_path, monkeypatch):
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    monkeypatch.setattr(cfg, "HISTORY_TOKEN_FILE", str(token_file))
    monkeypatch.setattr(cfg, "DATA_DIR", data)
    srv = httpd.serve_metrics(port=0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert _get(f"{base}/v1/incidents?days=7")[0] == 401
        assert _get(f"{base}/v1/incidents?days=7", "wrong" * 8)[0] == 401
        code, text = _get(f"{base}/v1/incidents/WorkerDown", TOKEN)
        assert code == 200 and "occurrence(s)" in text
        assert _get(f"{base}/metrics")[0] == 200                     # Prometheus still scrapes without a token
        assert _get(f"{base}/v1/elsewhere", TOKEN)[0] == 404
        token_file.write_text("short")                               # no usable token: no data
        assert _get(f"{base}/v1/incidents?days=7", "short")[0] == 401
    finally:
        srv.shutdown()


def test_the_toolset_reaches_the_bridge_like_the_observer_and_the_eval_serves_fixtures(tmp_path):
    pack = packs.load(V2 / "pack.json")
    prod = render.render(pack, V2)
    core = prod["holmes/toolsets/core.yaml"]
    bridge = f"http://host.openshell.internal:{pack['integrations']['bridge']['metrics_port']}"
    for tool in ("deftfolk_incident_history_list", "deftfolk_incident_history_for_alert",
                 "deftfolk_investigation_records_recent"):
        assert f"name: {tool}" in core
    assert f"'{bridge}/v1/incidents/'{{{{ alertname }}}}" in core
    ev = render.render(pack, V2, "http://host.containers.internal:41000")["holmes/toolsets/core.yaml"]
    assert "'http://host.containers.internal:41000/v1/investigations?count='" in ev
    shutil.copytree(V2, tmp_path / "p")
    d = json.loads((tmp_path / "p" / "pack.json").read_text())
    d["integrations"]["bridge"]["url"] = "http://bridge.internal:9110"
    (tmp_path / "p" / "pack.json").write_text(json.dumps(d))
    assert render.values(packs.load(tmp_path / "p" / "pack.json"))["BRIDGE_URL"] == "http://bridge.internal:9110"
    # the eval's fixtures observer serves the routes: /v1/incidents/<a> -> incidents__<a>
    fx = tmp_path / "fx"
    fx.mkdir()
    (fx / "incidents__WorkerDown.txt").write_text("WorkerDown: 3 occurrence(s)")
    from sre_core.observer import config as ocfg
    old = ocfg.FIXTURES
    ocfg.FIXTURES = fx
    try:
        assert server.route("/v1/incidents/WorkerDown", {}) == (200, "WorkerDown: 3 occurrence(s)")
    finally:
        ocfg.FIXTURES = old


def test_the_eval_answers_a_cases_frozen_incident_memory_with_the_bridges_own_code(tmp_path):
    from sre_core import eval_prometheus as ep
    from sre_core.observer import config as ocfg
    case = {"name": "trends", "question": "what recurred?", "expect": {"root_cause": ["x"]}, "fixtures": {"history": {
        "state": {"aa11bb22": {"alertname": "WorkerDown", "status": "resolved", "issue": 52,
                               "opened_at": "now-1d6h", "resolved_at": "now-1d5h10m"}},
        "investigations": [{"kind": "incident", "key": "WorkerDown-aa11bb22", "at": "now-1d6h", "model": "m",
                            "ok": True, "answer": "Diagnosis: OOM-killed at startup", "tool_calls": [{"tool": "x_logs"}]}]}}}
    now = dt.datetime.now(UTC).replace(microsecond=0)
    run = ep.anchored(case, now)
    assert run["fixtures"]["history"]["state"]["aa11bb22"]["opened_at"] == (now - dt.timedelta(hours=30)).isoformat()
    assert ep.SERIES_KEYS[-1] == "history" and not any(f.startswith("history") for f in
                                                         __import__("sre_core.evals").evals.fixture_files(run))
    fx = tmp_path / "fx"
    fx.mkdir()
    (fx / ep.HISTORY_FILE).write_text(json.dumps(run["fixtures"]["history"]))
    old = ocfg.FIXTURES
    ocfg.FIXTURES = fx
    try:
        code, text = server.route("/v1/incidents/WorkerDown", {})
        assert code == 200 and "1 occurrence(s)" in text and "time to resolve: median 50m" in text
        assert "OOM-killed at startup" in server.route("/v1/investigations", {"count": ["1"]})[1]
        assert "WorkerDown" in server.route("/v1/incidents", {"days": ["7"]})[1]
    finally:
        ocfg.FIXTURES = old


def test_other_alerts_firing_at_the_time_stay_in_alertmanagers_answer():
    from sre_core import evals
    other = {"labels": {"alertname": "SyntheticProbeFailing"}, "startsAt": "2026-12-20T13:45:00Z", "status": {"state": "active"}}
    case = {"name": "c", "alert": {"labels": {"alertname": "ContainerRestarting"}, "startsAt": "2026-12-20T13:40:00Z"},
            "expect": {}, "fixtures": {"alerts": [other, {"labels": {"alertname": "ContainerRestarting"}}]}}
    alerts = json.loads(evals.fixture_files(case)["alerts.txt"])
    assert [a["labels"]["alertname"] for a in alerts] == ["ContainerRestarting", "SyntheticProbeFailing"]
