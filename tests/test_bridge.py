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

NOW = dt.datetime(2026, 12, 26, 15, 0, tzinfo=dt.UTC)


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
