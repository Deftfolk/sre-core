"""Chat setup (docs/PLAN.md D1): idempotent, separate bot identities, a locked webhook, secrets 0600."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import chatops, pack  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json"


class FakeMM:
    def __init__(self):
        self.n, self.writes = 0, []
        self.users = {"owner": {"id": self._id(), "username": "owner", "is_bot": False, "roles": "system_user"}}
        self.channels, self.team_members, self.channel_members = {}, set(), set()
        self.hooks, self.commands, self.tokens = [], [], []

    def _id(self):
        self.n += 1
        return f"{self.n:026d}"

    def __call__(self, method, path, body=None):
        if method != "GET":
            self.writes.append((method, path))
        p = path.split("?")[0]
        if method == "GET" and p == "/teams/name/deftfolk":
            return 200, {"id": "t" * 26}
        if method == "GET" and "/channels/name/" in p:
            name = p.rsplit("/", 1)[1]
            return (200, self.channels[name]) if name in self.channels else (404, {})
        if method == "POST" and p == "/channels":
            self.channels[body["name"]] = {"id": self._id(), "name": body["name"], "type": body["type"]}
            return 201, self.channels[body["name"]]
        if method == "GET" and p.startswith("/users/username/"):
            u = self.users.get(p.rsplit("/", 1)[1])
            return (200, u) if u else (404, {})
        if method == "POST" and p == "/bots":
            u = {"id": self._id(), "username": body["username"], "is_bot": True, "roles": "system_user"}
            self.users[body["username"]] = u
            return 201, {"user_id": u["id"]}
        if method == "GET" and p.startswith("/users/") and p.count("/") == 2:
            return 200, next(u for u in self.users.values() if u["id"] == p.rsplit("/", 1)[1])
        if method == "GET" and "/members/" in p:
            return (200, {}) if p in self.team_members | self.channel_members else (404, {})
        if method == "POST" and p.endswith("/members"):
            uid = body["user_id"]
            (self.team_members if p.startswith("/teams") else self.channel_members).add(f"{p}/{uid}")
            return 201, {}
        if method == "POST" and p.endswith("/tokens"):
            self.tokens.append(p)
            return 201, {"token": f"tok-{len(self.tokens)}"}
        if method == "GET" and p == "/hooks/incoming":
            return 200, self.hooks
        if method == "POST" and p == "/hooks/incoming":
            self.hooks.append({"id": self._id(), **body})
            return 201, self.hooks[-1]
        if method == "GET" and p == "/commands":
            return 200, self.commands
        if method == "POST" and p == "/commands":
            self.commands.append({"id": self._id(), "token": "slash-tok", **body})
            return 201, self.commands[-1]
        raise AssertionError(f"unexpected {method} {path}")


def test_a_first_run_creates_everything_and_a_second_run_writes_nothing(tmp_path):
    mm, p, secrets = FakeMM(), pack.load(V2), tmp_path / "secrets"
    did = chatops.setup(mm, p, secrets, "http://bridge:19704/sre")
    assert "bot sre created" in did and "critical webhook created" in did
    assert not any("actuator" in d for d in did)                                # one bot: the agent's
    n = len(mm.writes)
    assert chatops.setup(mm, p, secrets, "http://bridge:19704/sre") == [] and len(mm.writes) == n
    ids = json.loads((secrets / "ids.json").read_text())
    assert ids["approver_ids"] == [mm.users["owner"]["id"]] and "actuator_bot_id" not in ids
    assert ids["decisions_channel_id"] == mm.channels["decisions"]["id"]          # where the write cards go
    for f in ("sre_chat_token", "critical_webhook_url", "slash_token", "ids.json"):
        assert stat.S_IMODE((secrets / f).stat().st_mode) == 0o600, f
    hook = mm.hooks[0]
    assert hook["channel_locked"] is True and hook["channel_id"] == mm.channels["sre-critical"]["id"]
    assert not (secrets / "actuator_chat_token").exists()


def test_a_human_or_admin_account_with_the_bots_name_is_refused(tmp_path):
    mm = FakeMM()
    mm.users["sre"] = {"id": mm._id(), "username": "sre", "is_bot": False, "roles": "system_user"}
    with pytest.raises(chatops.ChatSetupError, match="not a bot"):
        chatops.setup(mm, pack.load(V2), tmp_path, "http://b/sre")
    mm.users["sre"].update(is_bot=True, roles="system_user system_admin")
    with pytest.raises(chatops.ChatSetupError, match="extra roles"):
        chatops.setup(mm, pack.load(V2), tmp_path, "http://b/sre")


def test_an_unlocked_existing_webhook_is_refused(tmp_path):
    mm = FakeMM()
    mm.hooks.append({"id": "h" * 26, "display_name": "sre-critical", "channel_locked": False, "channel_id": "x"})
    with pytest.raises(chatops.ChatSetupError, match="not locked"):
        chatops.setup(mm, pack.load(V2), tmp_path, "http://b/sre")


def test_one_channel_in_every_role_is_private(tmp_path):
    mm, p = FakeMM(), pack.load(V2)
    p = {**p, "mattermost": {**p["mattermost"], "channels": {"critical": "ops", "decisions": "ops", "engineering": "ops",
                                                             "conversations": ["ops"]}}}
    chatops.setup(mm, p, tmp_path / "secrets", "http://bridge:19704/sre")
    assert mm.channels["ops"]["type"] == "P"


def test_free_and_non_critical_channels_exist_and_the_bot_is_in_them(tmp_path):
    d = json.loads(V2.read_text())
    d["mattermost"]["channels"].update(free=["ops-free"], non_critical="ops-warn")
    f = tmp_path / "pack.json"
    f.write_text(json.dumps(d))
    mm = FakeMM()
    chatops.setup(mm, pack.load(f, files=False), tmp_path / "secrets", "http://b/sre")
    assert {"ops-free", "ops-warn"} <= set(mm.channels)
    assert all(mm.channels[c]["type"] == "O" for c in ("ops-free", "ops-warn"))
    assert sum(mm.channels[c]["id"] in m for c in ("ops-free", "ops-warn") for m in mm.channel_members) == 2
