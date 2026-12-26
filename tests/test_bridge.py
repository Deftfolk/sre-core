"""The chat bridge (docs/PLAN.md B3), configured only from a product pack (Deftfolk's here). The key check is
end to end across the core: a card the bridge posts passes the actuator's own approval checks."""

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
KEY = "bridge-test-key-" + "k" * 24
APPROVER, BOT, CHANNEL, POST = "o" * 26, "b" * 26, "c" * 26, "p" * 26
# The bridge reads its configuration once, at import, from the environment and the pack.
os.environ.update({"SRE_PACK_FILE": str(V2 / "pack.json"), "ACTIONS_HMAC_KEY": KEY, "ACTIONS_APPROVER_IDS": APPROVER,
                   "MATTERMOST_BOT_TOKEN": "bot-token", "OPS_CONFIG_DIR": str(ROOT / "tests" / "no-config-dir")})

from sre_core import actuator as engine  # noqa: E402
from sre_core import runner  # noqa: E402
from sre_core.bridge import prompting as pr  # noqa: E402
from sre_core.bridge.lib import approvals, config as cfg, incident, telemetry  # noqa: E402

NOW = dt.datetime(2026, 12, 26, 15, 0, tzinfo=dt.timezone.utc)


def test_every_product_fact_comes_from_the_pack():
    assert cfg.PACK["id"] == "deftfolk-sre" and cfg.AGENT_LABEL == "deftfolk-sre SRE agent"
    assert cfg.METRIC_PREFIX == "deftfolk" and cfg.PROPOSAL_PROP == "sre_proposal_id"
    assert cfg.MM_URL == "http://deftfolk-mattermost:8065" and cfg.ALERTMANAGER == "http://127.0.0.1:19701"
    assert (cfg.DAILY_CAP, cfg.CHAT_DAILY_CAP, cfg.SLASH_PORT) == (50, 200, 19704)
    assert cfg.TEAM == "deftfolk" and cfg.DECISIONS_CHANNEL == "decisions" and cfg.HERMES_TEAMS == {"crew"}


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


class FakeMM:
    """The chat server as the bridge sees it (posting) and as the actuator sees it (reading)."""

    def __init__(self):
        self.posts = {}

    def http(self, method, url, token=None, body=None):
        if method == "GET" and "/channels/name/" in url:
            return {"id": CHANNEL}
        if method == "POST" and url.endswith("/posts"):
            self.posts[POST] = {"id": POST, "user_id": BOT, "channel_id": body["channel_id"], "root_id": "", "edit_at": 0,
                                "delete_at": 0, "message": body["message"], "props": body["props"],
                                "create_at": int((NOW + dt.timedelta(seconds=2)).timestamp() * 1000)}
            return {"id": POST}
        raise AssertionError(f"unexpected {method} {url}")

    # actuator side
    def bot_id(self):
        return BOT

    def get(self, path):
        if path.endswith("/reactions"):
            return [{"post_id": POST, "user_id": APPROVER, "emoji_name": "white_check_mark", "delete_at": 0,
                     "create_at": int((NOW + dt.timedelta(minutes=3)).timestamp() * 1000)}]
        return self.posts.get(path.rsplit("/", 1)[-1])


def test_a_card_the_bridge_posts_is_approvable_by_the_core_actuator(tmp_path):
    mm = FakeMM()
    acts = approvals.Actions(tmp_path / "actions.json", http=mm.http, clock=lambda: NOW, spawn=lambda fn: None,
                             gh_factory=lambda: None)
    out = acts.propose({"action": "restart_container", "params": {"target": "searxng"}, "reason": "SearxngDown"})
    assert out["posted"] is True
    st = json.loads((tmp_path / "actions.json").read_text())
    p = st["proposals"][out["id"]]["proposal"]
    post = mm.posts[POST]
    assert post["props"] == {"sre_proposal_id": p["id"]}
    # the actuator, built from the same pack, verifies the very card the bridge posted
    pack_dir = tmp_path / "pack"
    shutil.copytree(V2, pack_dir)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "actions_hmac_key").write_text(KEY)
    (secrets / "ids.json").write_text(json.dumps({"approver_ids": [APPROVER], "decisions_channel_id": CHANNEL}))
    r = runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run")
    verdict, why, d = engine.approval({"proposal": p, "post_id": POST}, r.cfg, r.key, NOW + dt.timedelta(minutes=5), mm,
                                      r.cards, r.texts)
    assert verdict == "approved", why
    assert d.by == APPROVER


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
    holmes = lambda prompt, *a, **k: {"result": "searxng exited", "tools": 2, "proposals": [
        {"action": "restart_container", "target": "searxng", "status": "queued"}]}  # noqa: E731
    incident.incidents(gh, dry_run=False, state_path=tmp_path / "state.json", holmes=holmes, now=NOW, alerts=[alert])
    assert calls[0][1] == "" and "Investigating" in calls[0][0] and "SearxngDown" in calls[0][0]
    assert calls[1][1] == "j" * 26 and "searxng exited" in calls[1][0]
    assert "A fix was proposed" in calls[1][0] and "Reactions on this post do nothing" in calls[1][0]


def test_an_incident_summary_with_a_proposal_points_to_the_card_not_to_itself(monkeypatch):
    monkeypatch.setattr(cfg, "MM_WEBHOOK", "http://mm/hooks/secret")
    posts = []
    post = lambda url, body, token=None: posts.append(body) or 200            # noqa: E731
    alert = {"labels": {"alertname": "SearxngDown", "severity": "warning"}}
    run = {"result": "searxng exited", "tools": 3, "proposals": [{"action": "restart_container", "target": "searxng",
                                                                  "status": "queued"}]}
    incident.notify_incident(alert, 6, run, post=post)
    text = posts[-1]["text"]
    assert "**A fix was proposed** (`restart_container` on `searxng`)" in text and "Reactions on this post do nothing" in text
    incident.notify_incident(alert, 6, {**run, "proposals": [{"action": "x", "target": "y", "status": "refused"}]}, post=post)
    assert "A fix was proposed" not in posts[-1]["text"]
    incident.notify_incident(alert, 6, {"result": "paused", "tools": 1, "pause_settled": {"state": "posted"}}, post=post)
    assert "HolmesGPT paused before a write" in posts[-1]["text"] and "Reactions on this post do nothing" in posts[-1]["text"]


def test_a_catalogued_pause_posts_one_card_and_a_check_mark_resumes_once(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sre_core.bridge.lib import common, llm, paging, pause_card
    from sre_core.guards import Catalog
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg, "MM_URL", "http://mm")
    monkeypatch.setattr(cfg, "MM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(cfg, "APPROVER_IDS", frozenset({APPROVER}))
    monkeypatch.setattr(paging, "_channel_ids", {cfg.DECISIONS_CHANNEL: CHANNEL})
    catalog = Catalog({"resume_sandbox": {
        "kind": "holmes_resume",
        "mcp": {"tools": ["resources_create_or_update"], "match": "demo-agent"},
        "targets": {"demo-agent": {"level": "APPROVE", "alerts": {"SandboxSuspended": {}}}}}})
    monkeypatch.setattr(cfg, "cards", lambda: SimpleNamespace(catalog=catalog))
    posted = []

    def http(method, url, token=None, body=None, auth_scheme="Bearer"):
        posted.append(body)
        return {"id": POST, "channel_id": CHANNEL}

    monkeypatch.setattr(common, "http_json", http)
    pause = {"model": "m", "conversation_history": [{"role": "system", "content": "s"}],
             "calls": [{"tool_call_id": "call-1", "tool_name": "resources_create_or_update",
                        "description": "set it running", "params": {"name": "sre--demo-agent"},
                        "action": "resume_sandbox", "target": "demo-agent"}],
             "alert": {"fingerprint": "abcdef1234", "labels": {"alertname": "SandboxSuspended"}}}
    assert pause_card.settle(pause) == {"state": "posted", "post_id": POST}
    assert "root_id" not in posted[0] and posted[0]["channel_id"] == CHANNEL
    assert posted[0]["props"][f"{cfg.PROP_PREFIX}_holmes_pause"] == "1"
    saved = llm.load_pause(POST)
    assert saved["state"] == "pending" and saved["message"] == posted[0]["message"]
    resumed = []
    monkeypatch.setattr(llm, "resume", lambda history, model, decisions: resumed.append(decisions) or "ran")

    def get(path):
        if path.endswith("/reactions"):
            return [{"post_id": POST, "user_id": APPROVER, "emoji_name": "white_check_mark", "delete_at": 0}]
        return {"id": POST, "user_id": BOT, "channel_id": CHANNEL, "message": saved["message"], "edit_at": 0,
                "props": {saved["prop"]: "1"}}

    replies = []
    assert pause_card.on_card_reaction(POST, BOT, get, lambda *a: replies.append(a)) == "approved"
    assert resumed[0] == [{"tool_call_id": "call-1", "approved": True}]
    assert llm.load_pause(POST)["state"] == "done"
    assert pause_card.on_card_reaction(POST, BOT, get, lambda *a: replies.append(a)) == "decided"
    assert len(resumed) == 1 and "Approved" in replies[0][2]

    monkeypatch.setattr(llm, "resume", lambda history, model, decisions: "ran")
    bare = {**pause, "calls": [{**pause["calls"][0], "action": "", "target": ""}]}
    refused = pause_card.settle(bare)
    assert refused["state"] == "refused" and refused["answer"] == "ran" and len(posted) == 1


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
