"""The chat bridge (docs/PLAN.md B3), configured only from a product pack (Deftfolk's here), and the chat side of
HolmesGPT's write approvals: a paused write becomes one card, and only an approver's re-read reaction resumes it."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"
APPROVER, BOT, CHANNEL, POST = "o" * 26, "b" * 26, "c" * 26, "p" * 26
# The bridge reads its configuration once, at import, from the environment and the pack.
os.environ.update({"SRE_PACK_FILE": str(V2 / "pack.json"), "ACTIONS_APPROVER_IDS": APPROVER,
                   "MATTERMOST_BOT_TOKEN": "bot-token", "OPS_CONFIG_DIR": str(ROOT / "tests" / "no-config-dir")})

from sre_core.bridge import prompting as pr  # noqa: E402
from sre_core.bridge.lib import config as cfg, incident, telemetry  # noqa: E402

NOW = dt.datetime(2026, 12, 26, 15, 0, tzinfo=dt.timezone.utc)


def test_every_product_fact_comes_from_the_pack():
    assert cfg.PACK["id"] == "deftfolk-sre" and cfg.AGENT_LABEL == "deftfolk-sre SRE agent"
    assert cfg.METRIC_PREFIX == "deftfolk"
    assert cfg.MM_URL == "http://deftfolk-mattermost:8065" and cfg.ALERTMANAGER == "http://127.0.0.1:19701"
    assert (cfg.DAILY_CAP, cfg.CHAT_DAILY_CAP, cfg.SLASH_PORT) == (50, 200, 19704)
    assert cfg.TEAM == "deftfolk" and cfg.DECISIONS_CHANNEL == "decisions" and cfg.DELEGATED_TEAMS == {"crew"}


def test_skills_route_by_annotation_then_the_packs_table_then_its_default():
    assert pr.skill_for("SandboxNotReady", {"skill": "agent-sandbox"}) == "agent-sandbox"
    assert pr.skill_for("SearxngDown") == "searxng-down"
    assert pr.skill_for("SomethingElse") == "container-crashloop"
    assert pr.skill_for("SearxngDown", {"skill": "Bad Name!"}) == "searxng-down"        # a malformed annotation is ignored
    assert "First fetch the skill `searxng-down`" in pr.incident_prompt({"labels": {"alertname": "SearxngDown"}})


def test_answers_carry_the_products_label_and_round_trip_through_the_footer():
    posted = "the answer" + pr.footer({"model": "m", "tools": 2})
    assert "deftfolk-sre SRE agent" in posted and pr.strip_footer(posted) == "the answer"


def test_the_owners_map_and_routing_come_from_the_pack(tmp_path):
    owners = {"pods": {"deftfolk": "deftfolk"}}
    lb = {"alertname": "ContainerRestarting", "pod": "deftfolk"}
    assert incident.owner_of(lb, owners) == "deftfolk" and incident.owner_of({"alertname": "X"}, owners) == cfg.DEFAULT_OWNER
    alerts = [{"labels": {"alertname": "A", "severity": "warning", "team": "crew"}, "fingerprint": "f1"},
              {"labels": {"alertname": "Watchdog", "severity": "warning"}, "fingerprint": "f2"},
              {"labels": {"alertname": "B", "severity": "critical"}, "fingerprint": "f3"}]
    assert [a["labels"]["alertname"] for a in incident.bridge_alerts(alerts)] == ["B"]


def test_bridge_metrics_take_the_packs_prefix():
    text = telemetry.Metrics().render()
    assert "deftfolk_bridge_investigations_total" in text and "__P__" not in text and "altinfra" not in text


def test_without_github_incidents_live_in_the_data_volume_and_the_investigation_goes_to_chat(tmp_path, monkeypatch):
    from sre_core.bridge.lib import github, store
    assert cfg.GITHUB_ON is False and isinstance(github.client(), github.LocalIssues)   # the pack turns GitHub off
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    posts: list[str] = []
    monkeypatch.setattr(incident.paging, "chat_post", lambda text, **kw: posts.append(text) or True)
    gh = github.LocalIssues(tmp_path / "issues.json")
    alert = {"fingerprint": "fp1", "startsAt": "2026-12-26T14:00:00Z", "status": {"state": "active"},
             "labels": {"alertname": "SearxngDown", "severity": "warning"}, "annotations": {}}
    holmes = lambda prompt, *a, **k: {"result": "searxng exited 137 (OOM); restart_container searxng.", "tools": 2}  # noqa: E731
    state = tmp_path / "state.json"
    incident.incidents(gh, dry_run=False, state_path=state, holmes=holmes, now=NOW, alerts=[alert])
    rec = store.load_state(state)["alerts"]["fp1"]
    issue = json.loads((tmp_path / "issues.json").read_text())["issues"][str(rec["issue"])]
    assert issue["state"] == "open" and "searxng exited 137" in issue["comments"][-1]
    assert any("local issue #1" in p and "exited 137 (OOM)" in p for p in posts)        # the full answer, not a link
    assert gh.find_issue(github.marker("fp1")) == 1 and gh.open_issues_titled("[incident]") == [(1, issue["title"])]
    incident.incidents(gh, dry_run=False, state_path=state, holmes=holmes, now=NOW + dt.timedelta(minutes=5), alerts=[])
    assert json.loads((tmp_path / "issues.json").read_text())["issues"]["1"]["state"] == "closed"
    assert github.issue_link("#1", 1) == "#1 (local issue #1)"


def test_posts_outside_the_critical_channel_go_through_the_bots_api_not_the_locked_webhook(monkeypatch):
    # audit (2026-12-25): the webhook is channel-locked to the critical channel, so handoffs (engineering) and the
    # digest (decisions) sent through it were rejected
    from sre_core.bridge.lib import paging
    monkeypatch.setattr(cfg, "MM_WEBHOOK", "http://mm/hooks/secret")
    monkeypatch.setattr(cfg, "MM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(cfg, "MM_URL", "http://mm")
    monkeypatch.setattr(paging, "_channel_ids", {cfg.ENGINEERING_CHANNEL: "e" * 26})
    calls = []
    post = lambda url, body, token=None: calls.append((url, body, token)) or 201   # noqa: E731
    assert paging.chat_post("handoff", channel=cfg.ENGINEERING_CHANNEL, post=post)
    url, body, token = calls[-1]
    assert url == "http://mm/api/v4/posts" and body["channel_id"] == "e" * 26 and token == "bot-token"
    assert paging.chat_post("page", post=post)                                       # no channel: the webhook
    assert calls[-1][0] == "http://mm/hooks/secret" and "channel" not in calls[-1][1]
    assert paging.chat_post("page", channel=cfg.CRITICAL_CHANNEL, post=post)         # critical: the webhook too
    assert calls[-1][0] == "http://mm/hooks/secret"


def test_an_investigation_opens_one_thread_and_the_answer_stays_in_it(tmp_path, monkeypatch):
    from sre_core.bridge.lib import github
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg, "MM_BOT_TOKEN", "bot-token")
    calls: list[tuple[str, str]] = []

    def journey(text, root_id="", **_kw):
        calls.append((text, root_id))
        return "j" * 26

    monkeypatch.setattr(incident.paging, "journey_post", journey)
    monkeypatch.setattr(incident.paging, "chat_post", lambda text, **kw: (_ for _ in ()).throw(AssertionError(text)))
    gh = github.LocalIssues(tmp_path / "issues.json")
    alert = {"fingerprint": "fp9", "startsAt": "2026-12-26T14:00:00Z", "status": {"state": "active"},
             "labels": {"alertname": "SearxngDown", "severity": "warning"}, "annotations": {}}
    holmes = lambda prompt, *a, **k: {"result": "searxng exited", "tools": 2,  # noqa: E731
                                      "pause": {"calls": [{"tool_call_id": "c1", "tool_name": "run_kubectl_command"}]}}
    monkeypatch.setattr(incident.pause_card, "settle", lambda pause: {"state": "posted", "post_id": "x" * 26})
    incident.incidents(gh, dry_run=False, state_path=tmp_path / "state.json", holmes=holmes, now=NOW, alerts=[alert])
    assert calls[0][1] == "" and "Investigating" in calls[0][0] and "SearxngDown" in calls[0][0]
    assert calls[1][1] == "j" * 26 and "searxng exited" in calls[1][0]
    assert "HolmesGPT paused before a tool that needs approval" in calls[1][0] and "Reactions on this post do nothing" in calls[1][0]


def test_an_incident_summary_with_a_paused_write_points_to_the_card_not_to_itself(monkeypatch):
    monkeypatch.setattr(cfg, "MM_WEBHOOK", "http://mm/hooks/secret")
    posts = []
    post = lambda url, body, token=None: posts.append(body) or 200            # noqa: E731
    alert = {"labels": {"alertname": "SearxngDown", "severity": "warning"}}
    incident.notify_incident(alert, 6, {"result": "searxng exited", "tools": 3}, post=post)
    assert "paused before a write" not in posts[-1]["text"]
    incident.notify_incident(alert, 6, {"result": "paused", "tools": 1, "pause_settled": {"state": "posted"}}, post=post)
    assert "HolmesGPT paused before a tool that needs approval" in posts[-1]["text"] and "Reactions on this post do nothing" in posts[-1]["text"]
    assert f"~{cfg.DECISIONS_CHANNEL}" in posts[-1]["text"]


def _approvals(monkeypatch, tmp_path):
    from sre_core.bridge.lib import common, paging
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(cfg, "MM_URL", "http://mm")
    monkeypatch.setattr(cfg, "MM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(cfg, "APPROVER_IDS", frozenset({APPROVER}))
    monkeypatch.setattr(paging, "_channel_ids", {cfg.DECISIONS_CHANNEL: CHANNEL})
    posted = []

    def http(method, url, token=None, body=None, auth_scheme="Bearer"):
        posted.append(body)
        return {"id": POST, "channel_id": CHANNEL}

    monkeypatch.setattr(common, "http_json", http)
    return posted


PAUSE = {"model": "m", "conversation_history": [{"role": "system", "content": "s"}],
         "calls": [{"tool_call_id": "call-1", "tool_name": "run_kubectl_command",
                    "description": "kubectl rollout restart deployment/agent-sandbox-controller -n agent-sandbox-system",
                    "params": {"command": "kubectl rollout restart deployment/agent-sandbox-controller"}}],
         "alert": {"fingerprint": "abcdef1234", "labels": {"alertname": "SandboxControllerDown"}}}


def _card_get(saved, emoji="white_check_mark"):
    def get(path):
        if path.endswith("/reactions"):
            return [{"post_id": POST, "user_id": APPROVER, "emoji_name": emoji, "delete_at": 0}]
        return {"id": POST, "user_id": BOT, "channel_id": CHANNEL, "message": saved["message"], "edit_at": 0,
                "props": {saved["prop"]: "1"}}
    return get


def test_any_upstream_write_pause_posts_one_card_and_a_check_mark_resumes_once(tmp_path, monkeypatch):
    from sre_core.bridge.lib import llm, pause_card
    posted = _approvals(monkeypatch, tmp_path)
    assert pause_card.settle(PAUSE) == {"state": "posted", "post_id": POST}          # no catalog: upstream's own tool
    assert "root_id" not in posted[0] and posted[0]["channel_id"] == CHANNEL
    assert posted[0]["props"][f"{cfg.PROP_PREFIX}_holmes_pause"] == "1"
    assert "`run_kubectl_command`" in posted[0]["message"] and "rollout restart" in posted[0]["message"]
    saved = llm.load_pause(POST)
    assert saved["state"] == "pending" and saved["message"] == posted[0]["message"]
    resumed = []
    monkeypatch.setattr(llm, "resume", lambda history, model, decisions: resumed.append(decisions) or "ran")
    replies = []
    assert pause_card.on_card_reaction(POST, BOT, _card_get(saved), lambda *a: replies.append(a)) == "approved"
    assert resumed[0] == [{"tool_call_id": "call-1", "approved": True}]
    assert llm.load_pause(POST)["state"] == "done"
    assert pause_card.on_card_reaction(POST, BOT, _card_get(saved), lambda *a: replies.append(a)) == "decided"
    assert len(resumed) == 1 and "Approved. HolmesGPT ran the write." in replies[0][2]


def test_a_deny_wins_and_nothing_runs(tmp_path, monkeypatch):
    from sre_core.bridge.lib import llm, pause_card
    _approvals(monkeypatch, tmp_path)
    assert pause_card.settle(PAUSE)["state"] == "posted"
    resumed = []
    monkeypatch.setattr(llm, "resume", lambda history, model, decisions: resumed.append(decisions) or "not run")
    replies = []
    assert pause_card.on_card_reaction(POST, BOT, _card_get(llm.load_pause(POST), "x"),
                                       lambda *a: replies.append(a)) == "denied"
    assert resumed[0][0]["approved"] is False and "Denied" in replies[0][2]


def test_the_kill_switch_denies_before_the_card_and_at_the_moment_of_approval(tmp_path, monkeypatch):
    from sre_core.bridge.lib import llm, pause_card
    posted = _approvals(monkeypatch, tmp_path)
    resumed = []
    monkeypatch.setattr(llm, "resume", lambda history, model, decisions: resumed.append(decisions) or "not run")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "disabled").write_text("")
    refused = pause_card.settle(PAUSE)                                    # switched off: no card, every call denied
    assert refused["state"] == "refused" and not posted and resumed[-1][0]["approved"] is False
    (tmp_path / "config" / "disabled").unlink()
    assert pause_card.settle(PAUSE)["state"] == "posted"
    (tmp_path / "config" / "disabled").write_text("")                    # switched off after the card was posted
    replies = []
    assert pause_card.on_card_reaction(POST, BOT, _card_get(llm.load_pause(POST)),
                                       lambda *a: replies.append(a)) == "denied"
    assert resumed[-1][0]["approved"] is False and "kill switch" in replies[0][2]


def test_without_an_approver_a_write_is_denied_not_posted(tmp_path, monkeypatch):
    from sre_core.bridge.lib import llm, pause_card
    posted = _approvals(monkeypatch, tmp_path)
    monkeypatch.setattr(cfg, "APPROVER_IDS", frozenset())
    monkeypatch.setattr(llm, "resume", lambda history, model, decisions: "not run")
    out = pause_card.settle(PAUSE)
    assert out["state"] == "refused" and "no approver" in out["detail"] and not posted


def test_a_pause_reaction_re_reads_with_get_not_the_two_argument_api(tmp_path, monkeypatch):
    """The websocket handler used to pass _api, which is (method, path). One path argument TypeErrors."""
    from sre_core.bridge.lib import conversations, llm, slash
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg, "MM_URL", "http://mm")
    monkeypatch.setattr(cfg, "MM_BOT_TOKEN", "bot-token")
    message = "paused"
    llm.save_pause(POST, {"state": "pending", "calls": [{"tool_call_id": "call-1"}],
                          "conversation_history": [{"role": "user", "content": "x"}], "model": "m",
                          "message": message, "channel_id": CHANNEL, "prop": "sre_holmes_pause", "prop_value": "1"})
    seen = []

    def http(method, url, token=None, body=None, auth_scheme="Bearer"):
        seen.append((method, url))
        if url.endswith("/reactions"):
            return []
        return {"id": POST, "user_id": BOT, "channel_id": CHANNEL, "message": message, "edit_at": 0,
                "props": {"sre_holmes_pause": "1"}}

    chat = slash.Chat(tmp_path / "chat.json", holmes=lambda prompt: {}, post=lambda *a: 200)
    conv = conversations.Conversations(chat, http=http, post=lambda *a: 200, answer=False)
    conv.me = {"id": BOT, "username": "sre-agent"}
    outcome = conv.on_reaction({"user_id": APPROVER, "post_id": POST, "emoji_name": "white_check_mark"})
    assert outcome == "pending"
    assert seen[0] == ("GET", f"http://mm/api/v4/posts/{POST}")
    assert seen[1][0] == "GET" and seen[1][1].endswith("/reactions")


def test_resume_sends_tool_decisions_with_approval_enabled(monkeypatch):
    import json
    from sre_core.bridge.lib import llm

    class Resp:
        def __iter__(self):
            yield "event: ai_answer_end"
            yield 'data: {"analysis": "done"}'
            yield ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    seen = {}

    def urlopen(req, timeout=0):
        seen["body"] = json.loads(req.data.decode())
        return Resp()

    monkeypatch.setattr(llm.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(cfg, "HOLMES_URL", "http://holmes")
    monkeypatch.setattr(cfg, "holmes_api_key", lambda: "")
    assert llm.resume([{"role": "system", "content": "s"}], "m", [{"tool_call_id": "c", "approved": True}]) == "done"
    assert seen["body"]["enable_tool_approval"] is True and seen["body"]["tool_decisions"][0]["approved"] is True
    assert seen["body"]["ask"] == ""


def test_alertmanager_does_the_matching_for_the_packs_alert_selector(monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    seen = []
    monkeypatch.setattr(incident.common, "http_json", lambda method, url, *a, **k: seen.append(url) or [])
    monkeypatch.setattr(cfg, "ALERT_SELECTOR", [])
    incident.fetch_alerts()
    assert "filter" not in parse_qs(urlsplit(seen[-1]).query)                  # no selector: every alert
    monkeypatch.setattr(cfg, "ALERT_SELECTOR", ['namespace=~"openshell|agent-sandbox-system"', 'component="openshell"'])
    incident.fetch_alerts()
    assert parse_qs(urlsplit(seen[-1]).query)["filter"] == ['namespace=~"openshell|agent-sandbox-system"',
                                                              'component="openshell"']


def test_every_listed_alertmanager_is_read_and_one_down_fails_the_fetch(monkeypatch):
    # OpenShift keeps platform alerts and user-workload alerts in two Alertmanagers
    from sre_core.bridge.lib import config as cfg, incident, common
    monkeypatch.setattr(cfg, "ALERTMANAGER", "https://am-user:9095")
    monkeypatch.setattr(cfg, "ALERTMANAGERS_ALSO", ("https://am-main:9094",))
    monkeypatch.setattr(cfg, "ALERT_SELECTOR", ())
    data = {"https://am-user:9095": [{"fingerprint": "a"}], "https://am-main:9094": [{"fingerprint": "a"}, {"fingerprint": "b"}]}
    monkeypatch.setattr(common, "http_json", lambda m, url, *a, **k: data[url.split("/api/")[0]])
    assert sorted(x["fingerprint"] for x in incident.fetch_alerts()) == ["a", "b"]

    def down(m, url, *a, **k):
        if "am-main" in url:
            raise OSError("unreachable")
        return data[url.split("/api/")[0]]
    monkeypatch.setattr(common, "http_json", down)
    import pytest
    with pytest.raises(OSError):
        incident.fetch_alerts()


def test_critical_alerts_are_investigated_before_warnings():
    from sre_core.bridge.lib import incident
    import datetime as dt
    alerts = [{"fingerprint": "w", "labels": {"severity": "warning"}, "status": {"state": "active"}},
              {"fingerprint": "c", "labels": {"severity": "critical"}, "status": {"state": "active"}}]
    state = {"alerts": {"w": {"status": "firing", "last_day": "d", "investigation": {"state": "pending", "queued_at": "2026-01-01T00:00:00Z"}},
                        "c": {"status": "firing", "last_day": "d", "investigation": {"state": "pending", "queued_at": "2026-01-02T00:00:00Z"}}}}
    order = [fp for a, fp in incident.plan(alerts, state, "d", dt.datetime(2026, 1, 3, tzinfo=dt.timezone.utc)) if a == "investigate"]
    assert order == ["c", "w"]                     # critical first, though it was queued later


def test_investigations_run_in_parallel_and_their_results_land_in_queue_order(tmp_path, monkeypatch):
    # live (2026-12-27): one Holmes call at a time left a cluster's alert backlog waiting half an hour
    import threading, time
    from sre_core.bridge.lib import github, store
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg, "MAX_PARALLEL_INVESTIGATIONS", 3)
    monkeypatch.setattr(incident.paging, "chat_post", lambda text, **kw: True)
    monkeypatch.setattr(incident.paging, "journey_post", lambda *a, **k: "")
    gh = github.LocalIssues(tmp_path / "issues.json")
    alerts = [{"fingerprint": f"fp{i}", "startsAt": "2026-12-26T14:00:00Z", "status": {"state": "active"},
               "labels": {"alertname": f"A{i}", "severity": "warning"}, "annotations": {}} for i in range(3)]
    live, peak, lock = [0], [0], threading.Lock()

    def holmes(prompt, *a, **k):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.2)
        with lock:
            live[0] -= 1
        if "A1" in prompt:
            raise RuntimeError("model down")                  # one failure never stops the others
        return {"result": "answer for " + ("A0" if "A0" in prompt else "A2"), "tools": 1}
    state = tmp_path / "state.json"
    incident.incidents(gh, dry_run=False, state_path=state, holmes=holmes, now=NOW, alerts=alerts, max_runs=3)
    recs = store.load_state(state)["alerts"]
    assert peak[0] == 3                                       # all three were in flight together
    assert recs["fp0"]["investigation"]["state"] == "done" and recs["fp2"]["investigation"]["state"] == "done"
    assert recs["fp1"]["investigation"]["state"] == "retry"
