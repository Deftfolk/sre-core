"""Executors, plugins and the product-agnostic actuator (docs/PLAN.md A3). Fakes only."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import actuator as engine  # noqa: E402
from sre_core import cards, executors as ex, guards, runner  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"
NOW = dt.datetime(2026, 12, 26, 15, 0, tzinfo=dt.timezone.utc)
KEY = b"k" * 32
OWNER, BOT, POST, CHANNEL = "o" * 26, "b" * 26, "p" * 26, "c" * 26


class FakeIO:
    def __init__(self, answers=None, firing=None):
        self.answers, self.cmds, self.firing_alerts = answers or {}, [], firing or []
        self.t = NOW + dt.timedelta(minutes=5)

    def run(self, argv, timeout=60, env=None, cwd=None, input=None):
        cmd = " ".join(map(str, argv))
        self.cmds.append(cmd)
        for key, (rc, out) in self.answers.items():
            if key in cmd:
                return subprocess.CompletedProcess(argv, rc, out, "")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    def http(self, method, url, token=None, body=None, headers=None, timeout=15):
        assert "/api/v2/alerts" in url
        return self.firing_alerts

    def now(self):
        return self.t

    def sleep(self, s):
        pass


# ── executors ───────────────────────────────────────────────────────────────────────────────────────────────

def _ctx(tmp_path, io, mode="execute"):
    from sre_core import pack
    return ex.Context(io, pack.load(V2 / "pack.json"), None, V2, tmp_path, mode)


def _p(action="restart_container", target="searxng", **extra):
    return {"id": "act-0123456789abcdef", "action": action, "params": {"target": target}, **extra}


def test_ansible_playbook_checks_first_and_dry_run_stops_after_the_check(tmp_path):
    io = FakeIO()
    assert ex.ansible_playbook(_ctx(tmp_path, io), _p())[0] == "executed"
    assert io.cmds[0].endswith("--check") and not io.cmds[1].endswith("--check") and "action_target" in io.cmds[1]
    io = FakeIO()
    assert ex.ansible_playbook(_ctx(tmp_path, io, "dry-run"), _p())[0] == "dry-run" and len(io.cmds) == 1
    io = FakeIO({"--check": (2, "precondition failed")})
    status, detail = ex.ansible_playbook(_ctx(tmp_path, io), _p())
    assert status == "failed" and "nothing was changed" in detail and len(io.cmds) == 1
    assert ex.ansible_playbook(_ctx(tmp_path, FakeIO()), _p(action="no_such"))[0] == "refused"


def test_container_exec_json_reports_the_last_json_line_and_maps_exit_codes(tmp_path):
    run = ex.container_exec_json("app-worker", ["python", "-m", "app.control", "pause"], {0: "executed", 3: "refused"})
    io = FakeIO({"app.control": (3, 'log line\n{"outcome": "refused", "refusal": "positions open"}')})
    status, detail = run(_ctx(tmp_path, io), _p())
    assert status == "refused" and '"refusal": "positions open"' in detail and io.cmds[0].startswith("podman exec app-worker")


def test_repin_changes_only_when_the_current_pin_is_from():
    text = "agi_image: r@sha256:aaa\nui_image: r@sha256:bbb\n"
    assert ex.repin(text, {"agi_image": {"from": "r@sha256:aaa", "to": "r@sha256:ccc"}}) == \
        "agi_image: r@sha256:ccc\nui_image: r@sha256:bbb\n"
    with pytest.raises(ValueError, match="pinned"):
        ex.repin(text, {"agi_image": {"from": "r@sha256:zzz", "to": "r@sha256:ccc"}})
    with pytest.raises(ValueError, match="not pinned"):
        ex.repin(text, {"db_image": {"from": "x", "to": "y"}})


def test_plugins_load_only_from_inside_the_pack_and_must_register(tmp_path):
    pack_dir = tmp_path / "pack"
    pack_dir.mkdir()
    (pack_dir / "plugins.py").write_text("def register(r):\n    r.gate('market_closed', lambda ctx, p: (True, 'closed'))\n")
    (tmp_path / "outside.py").write_text("def register(r):\n    pass\n")
    (pack_dir / "empty.py").write_text("x = 1\n")
    reg = ex.Registry()
    ex.load_plugins(pack_dir, "plugins.py", reg)
    assert "market_closed" in reg.gates
    with pytest.raises(ex.PluginError, match="inside the pack"):
        ex.load_plugins(pack_dir, "../outside.py", ex.Registry())
    with pytest.raises(ex.PluginError, match="no register"):
        ex.load_plugins(pack_dir, "empty.py", ex.Registry())
    with pytest.raises(ValueError, match="already registered"):
        ex.load_plugins(pack_dir, "plugins.py", reg)


# ── the runner ──────────────────────────────────────────────────────────────────────────────────────────────

def _runner(tmp_path, io, catalog_actions=None, gates=None, mode="execute"):
    from sre_core import pack
    p = pack.load(V2 / "pack.json")
    f = tmp_path / "catalog.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"actions": catalog_actions or {"restart_container": {
        "kind": "fake", "summary": "restart container", "targets": {"searxng": {"level": "APPROVE", "alerts": {"SearxngDown": {}}}},
        **({"gates": list(gates)} if gates else {})}}}))
    reg = ex.Registry()
    ran = []
    reg.executor("fake", lambda ctx, prop: (ran.append(prop["id"]) or ("executed", "restarted")))
    for name, fn in (gates or {}).items():
        reg.gate(name, fn)
    cat = guards.load_catalog(f, frozenset(reg.executors))
    state = tmp_path / "state"
    r = runner.Runner(io, p, V2, state, cat, reg, KEY, {"approver_ids": [OWNER], "decisions_channel_id": CHANNEL}, mode)
    return r, ran


def _propose(r, trigger=None, level=None, target="searxng"):
    return cards.new_proposal(KEY, r.signer, r.cc, "restart_container", {"target": target}, "down", None, "host-cli",
                              NOW, 30, level=level, trigger=trigger)


class FakeMM:
    def __init__(self, r, p, emoji="white_check_mark"):
        self.post = {"id": POST, "user_id": BOT, "channel_id": CHANNEL, "root_id": "", "edit_at": 0, "delete_at": 0,
                     "create_at": int((NOW + dt.timedelta(seconds=2)).timestamp() * 1000),
                     "message": f":warning: **Action proposed:** {r.cc.describe(p)}\n**Approvers:** react :{r.cc.approve_emoji(p['action'])}: to approve",
                     "props": {r.pack["chat"]["proposal_prop"]: p["id"]}}
        self.reactions = [{"post_id": POST, "user_id": OWNER, "emoji_name": emoji, "delete_at": 0,
                           "create_at": int((NOW + dt.timedelta(minutes=3)).timestamp() * 1000)}]

    def bot_id(self):
        return BOT

    def get(self, path):
        return self.reactions if path.endswith("/reactions") else self.post


class FakeBridge:
    def __init__(self, pairs):
        self.pairs, self.outcomes = pairs, []

    def export(self):
        return self.pairs

    def outcome(self, o):
        self.outcomes.append(o)
        return True


def test_an_approved_owner_card_runs_its_executor_once_then_the_rate_limit_holds(tmp_path):
    io = FakeIO()
    r, ran = _runner(tmp_path, io)
    p = _propose(r, level="APPROVE")
    report = r.cycle(FakeBridge([{"proposal": p, "post_id": POST}]), FakeMM(r, p))
    assert ran == [p["id"]] and "executed" in report[0]
    q = _propose(r)
    report = r.cycle(FakeBridge([{"proposal": q, "post_id": POST}]), FakeMM(r, q))
    assert ran == [p["id"]] and "rate limit" in report[0]


def test_an_alert_trigger_needs_alertmanager_and_a_repeat_trips_the_breaker(tmp_path):
    fp = "abcdef12"
    firing = [{"fingerprint": fp, "labels": {"alertname": "SearxngDown"}, "status": {"state": "active"},
               "startsAt": (NOW - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")}]
    trig = {"kind": "alert", "alertname": "SearxngDown", "fingerprint": fp}
    r, ran = _runner(tmp_path, FakeIO(firing=[]))
    p = _propose(r, trigger=trig)
    assert "no firing alert" in r.cycle(FakeBridge([{"proposal": p, "post_id": POST}]), FakeMM(r, p))[0] and not ran
    r, ran = _runner(tmp_path / "2", FakeIO(firing=firing))
    p = _propose(r, trigger=trig)
    r.cycle(FakeBridge([{"proposal": p, "post_id": POST}]), FakeMM(r, p))
    assert ran == [p["id"]] and p["id"] in r.guard_state()["watch"]
    r.limits = guards.Limits(per_target_hours=0)                     # isolate the loop breaker from the rate limit
    r.io.t += dt.timedelta(minutes=1)
    q = _propose(r, trigger=trig)
    report = r.cycle(FakeBridge([{"proposal": q, "post_id": POST}]), FakeMM(r, q))
    assert "loop breaker" in report[0] and len(ran) == 1 and r.guard_state()["breakers"]


def test_product_gates_hold_an_action_and_a_level_mismatch_is_refused(tmp_path):
    shut = {"market_open": lambda ctx, p: (False, "the market is open")}
    r, ran = _runner(tmp_path, FakeIO(), gates=shut)
    p = _propose(r)
    assert "waiting — market_open: the market is open" in r.cycle(FakeBridge([{"proposal": p, "post_id": POST}]), FakeMM(r, p))[0]
    r, ran = _runner(tmp_path / "2", FakeIO())
    p = _propose(r, level="NEVER-AUTO")
    assert "the card says level NEVER-AUTO" in r.cycle(FakeBridge([{"proposal": p, "post_id": POST}]), FakeMM(r, p))[0]


def test_postconditions_audit_an_alert_that_did_not_resolve(tmp_path):
    fp = "abcdef12"
    io = FakeIO(firing=[{"fingerprint": fp, "labels": {"alertname": "SearxngDown"}, "status": {"state": "active"},
                         "startsAt": (NOW - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}])
    r, _ = _runner(tmp_path, io)
    st = r.guard_state()
    st["watch"]["act-x"] = {"proposal": {"id": "act-x", "action": "restart_container", "trigger": {"fingerprint": fp}},
                            "at": (io.t - dt.timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ"), "post_id": POST}
    r.save_guard_state(st)
    assert r.postconditions(io.t) == ["act-x: postcondition-failed",
                                      "PAGE-PENDING act-x: the postcondition failure could not be posted; retrying"]
    events = [json.loads(x)["event"] for x in (r.state_dir / "audit.jsonl").read_text().splitlines()]
    assert events[-2:] == ["postcondition-failed", "failed"]
    pages = []
    r.page = lambda text, root: pages.append((text, root)) or "q" * 26           # the chat server is back
    assert r.postconditions(io.t) == [] and r.guard_state()["pages"] == {}
    (text, root), = pages
    assert root == POST and text.startswith("@channel") and "act-x" in text and "nothing is retried" in text
    assert r.postconditions(io.t) == [] and len(pages) == 1                      # paged once


def test_from_files_builds_a_runner_from_the_pack_catalog_plugins_and_secrets(tmp_path):
    pack_dir = tmp_path / "pack"
    shutil.copytree(V2, pack_dir)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "actions_hmac_key").write_bytes(KEY + b"\n")
    (secrets / "ids.json").write_text(json.dumps({"approver_ids": [OWNER], "decisions_channel_id": CHANNEL}))
    r = runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=FakeIO())
    assert r.key == KEY and r.cc.names == ("restart_container",) and r.texts.proposal_prop == "sre_proposal_id"
    cat = json.loads((pack_dir / "catalog.json").read_text())
    cat["actions"]["restart_container"]["gates"] = ["missing_gate"]
    (pack_dir / "catalog.json").write_text(json.dumps(cat))
    with pytest.raises(guards.CatalogError, match="not registered"):
        runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=FakeIO())


def test_the_cli_parses_its_arguments():
    from sre_core import __main__ as cli
    with pytest.raises(SystemExit):
        cli.main(["actuator", "--pack", "x"])


# ── actuator-only signing: HolmesGPT's queued requests → signed card → approval → once ─────────────────────

class ChatServer:
    """The actuator posts cards and outcomes with its own bot and reads reactions back."""

    def __init__(self, io):
        self.posts, self.reactions, self.io = {}, [], io

    def post(self, text, root, props):
        pid = (chr(ord("a") + len(self.posts)) * 26)
        self.posts[pid] = {"id": pid, "user_id": BOT, "channel_id": CHANNEL, "root_id": root, "edit_at": 0,
                           "delete_at": 0, "message": text, "props": props,
                           "create_at": int((self.io.now() + dt.timedelta(seconds=2)).timestamp() * 1000)}
        return pid

    def bot_id(self):
        return BOT

    def get(self, path):
        if path.endswith("/reactions"):
            return self.reactions
        return self.posts.get(path.rsplit("/", 1)[-1])


def test_a_queued_holmes_request_becomes_an_actuator_signed_card_and_runs_once_when_approved(tmp_path):
    fp = "abcdef12"
    firing = [{"fingerprint": fp, "labels": {"alertname": "SearxngDown"}, "status": {"state": "active"},
               "startsAt": (NOW - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")}]
    io = FakeIO(firing=firing)
    r, ran = _runner(tmp_path, io)
    chat = ChatServer(io)
    report = r.intake([{"action": "restart_container", "target": "searxng", "reason": "exited 137",
                        "alertname": "SearxngDown", "fingerprint": fp}], chat.post)
    assert report[0].endswith("posted")
    (pid, rec), = r.open_state().items()
    p = rec["proposal"]
    assert p["level"] == "APPROVE" and p["trigger"]["alertname"] == "SearxngDown" and r.signer.verify_proposal(KEY, p)
    assert chat.posts[rec["post_id"]]["props"] == {r.pack["chat"]["proposal_prop"]: pid}
    chat.reactions = [{"post_id": rec["post_id"], "user_id": OWNER, "emoji_name": "white_check_mark", "delete_at": 0,
                       "create_at": int((io.now() + dt.timedelta(minutes=1)).timestamp() * 1000)}]
    io.t += dt.timedelta(minutes=2)
    bridge = runner.LocalBridge(r, chat.post)
    out = r.cycle(bridge, chat)
    assert ran == [pid] and "executed" in out[0] and r.open_state() == {}
    assert r.guard_state()["watch"][pid]["post_id"] == rec["post_id"]          # a failed postcondition pages there
    assert any("**executed**" in x["message"] and x["root_id"] == rec["post_id"] for x in chat.posts.values())
    assert r.cycle(bridge, chat) == [] and ran == [pid]                          # retired: never twice


def test_intake_refuses_a_request_a_guard_blocks(tmp_path):
    r, _ = _runner(tmp_path, FakeIO())
    st = r.guard_state()
    st["breakers"]["restart_container/searxng"] = {"at": "x", "why": "looped"}
    r.save_guard_state(st)
    report = r.intake([{"action": "restart_container", "target": "searxng", "reason": "x", "alertname": "SearxngDown",
                        "fingerprint": "abcdef12"}], ChatServer(FakeIO()).post)
    assert "refused" in report[0] and "loop breaker" in report[0] and r.open_state() == {}


def test_the_executor_falls_back_to_the_cores_playbook_and_passes_the_mapped_container(tmp_path):
    from sre_core import pack
    io = FakeIO()
    cat = guards.Catalog({"restart_container": {"kind": "ansible_playbook", "targets": {
        "searxng": {"level": "APPROVE", "container": "deftfolk-searxng"}}}})
    ctx = ex.Context(io, pack.load(V2 / "pack.json"), cat, V2, tmp_path, "execute")
    p = _p()
    (V2 / "playbooks" / "restart_container.yml").rename(tmp_path / "moved.yml")
    try:
        assert ex.ansible_playbook(ctx, p)[0] == "executed"
    finally:
        (tmp_path / "moved.yml").rename(V2 / "playbooks" / "restart_container.yml")
    assert "playbooks/actions/restart_container.yml" in io.cmds[0] and '"action_container": "deftfolk-searxng"' in io.cmds[0]


def test_the_core_action_playbooks_pass_syntax_check():
    import shutil as sh
    if not sh.which("ansible-playbook"):
        pytest.skip("ansible not installed")
    for f in sorted(ex.CORE_PLAYBOOKS.glob("*.yml")):
        import os
        out = subprocess.run([sh.which("ansible-playbook"), "--syntax-check", str(f)], capture_output=True, text=True,
                             timeout=120, env={**os.environ, "ANSIBLE_LOCALHOST_WARNING": "False",
                                               "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False"})
        assert out.returncode == 0, f.name + out.stdout + out.stderr


# ── the kill switch (R0.1, #7) ──────────────────────────────────────────────────────────────────────────────

def test_an_approved_card_is_refused_while_a_kill_switch_is_present(tmp_path):
    r, ran = _runner(tmp_path, FakeIO())
    stop = tmp_path / "config" / "disabled"
    r.kill_switches = (stop,)
    stop.parent.mkdir()
    stop.write_text("")
    p = _propose(r, level="APPROVE")
    bridge = FakeBridge([{"proposal": p, "post_id": POST}])
    report = r.cycle(bridge, FakeMM(r, p))
    assert not ran and "refused" in report[0] and "kill switch present" in report[0]
    events = [json.loads(x)["event"] for x in (r.state_dir / "audit.jsonl").read_text().splitlines()]
    assert "started" not in events and events[-1] == "refused"
    assert bridge.outcomes and bridge.outcomes[0]["status"] == "refused"       # posted back in the card's thread
    stop.unlink()                                                              # a refused card never runs later
    assert r.cycle(bridge, FakeMM(r, p)) == [] and not ran


def test_intake_signs_nothing_while_a_kill_switch_is_present(tmp_path):
    r, _ = _runner(tmp_path, FakeIO())
    stop = tmp_path / "disabled"
    stop.write_text("")
    r.kill_switches = (stop,)
    chat = ChatServer(FakeIO())
    report = r.intake([{"action": "restart_container", "target": "searxng", "reason": "x", "alertname": "SearxngDown",
                        "fingerprint": "abcdef12"}], chat.post)
    assert "kill switch present" in report[0] and r.open_state() == {} and not chat.posts


def test_the_kill_switch_defaults_to_the_config_directory_the_pack_sits_in(tmp_path):
    pack_dir = tmp_path / "config" / "sre-pack"
    shutil.copytree(V2, pack_dir)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "actions_hmac_key").write_bytes(KEY)
    (secrets / "ids.json").write_text(json.dumps({"approver_ids": [OWNER], "decisions_channel_id": CHANNEL}))
    r = runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=FakeIO())
    assert r.kill_switches == ((tmp_path / "config" / "disabled").resolve(),) and r.killed() == ""
    (tmp_path / "config" / "disabled").write_text("")
    assert r.killed().endswith("disabled")
    other = tmp_path / "off"
    r = runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=FakeIO(),
                          kill_switches=(other,))
    assert r.kill_switches == (other,) and r.killed() == ""


# ── what the CLI's runner is given (R0.2, #8) ───────────────────────────────────────────────────────────────

def _pack_copy(tmp_path, catalog=None, auth=None, plugin=None):
    pack_dir = tmp_path / "config" / "sre-pack"
    shutil.copytree(V2, pack_dir)
    pk = json.loads((pack_dir / "pack.json").read_text())
    if auth is not None:
        pk["integrations"]["alertmanager"]["auth"] = auth
    if plugin:
        (pack_dir / "plugins.py").write_text(plugin)
        pk["actions"]["plugins"] = "plugins.py"
    (pack_dir / "pack.json").write_text(json.dumps(pk))
    if catalog:
        (pack_dir / "catalog.json").write_text(json.dumps(catalog))
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "actions_hmac_key").write_bytes(KEY)
    (secrets / "ids.json").write_text(json.dumps({"approver_ids": [OWNER], "decisions_channel_id": CHANNEL}))
    return pack_dir, secrets


RESTART = {"actions": {"restart_pod": {"kind": "restart_workload", "targets": {"app-pod": {"level": "APPROVE"}}}}}
LOCK_PLUGIN = ("def register(r):\n    r.setting('lock_program', '/opt/app/deploy_lock.py')\n"
               "    r.setting('lock', '/var/lib/app/deploy.lock')\n")


def test_restart_workload_without_a_deploy_lock_is_refused_when_the_catalog_loads(tmp_path):
    pack_dir, secrets = _pack_copy(tmp_path, catalog=RESTART)
    with pytest.raises(guards.CatalogError, match="lock_program, lock"):
        runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=FakeIO())


def test_the_plugin_gives_the_deploy_lock_and_the_pack_gives_the_openshell_cli(tmp_path):
    pack_dir, secrets = _pack_copy(tmp_path, catalog=RESTART, plugin=LOCK_PLUGIN)
    r = runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "execute", io=FakeIO())
    from sre_core import pack as packs                                   # state-root relative, as the observer reads it
    assert r.extra["lock_program"] == "/opt/app/deploy_lock.py" and r.extra["openshell_cli"] == packs.openshell_cli(r.pack)
    assert str(r.extra["openshell_cli"]).endswith("openshell/os") and pack_dir not in r.extra["openshell_cli"].parents
    io = FakeIO({"podman pod inspect": (0, "Running")})
    r.io = io
    p = {"id": "act-0123456789abcdef", "action": "restart_pod", "params": {"target": "app-pod"}}
    status, _ = ex.restart_workload(r.ctx(), p)                            # the real CLI's path: no KeyError
    assert "deploy_lock.py acquire --lock /var/lib/app/deploy.lock" in io.cmds[0] and status in ("executed", "failed")
    assert any("deploy_lock.py release" in c for c in io.cmds)


def test_alertmanager_auth_comes_from_the_secrets_directory_and_fails_closed(tmp_path):
    pack_dir, secrets = _pack_copy(tmp_path, auth=True)
    with pytest.raises(Exception, match="alertmanager_basic_b64"):
        runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=FakeIO())
    (secrets / "alertmanager_basic_b64").write_text("dTpw\n")
    seen = []

    class AuthIO(FakeIO):
        def http(self, method, url, token=None, body=None, headers=None, timeout=15):
            seen.append(headers)
            return []

    r = runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=AuthIO())
    assert r.firing() == [] and seen == [{"Authorization": "Basic dTpw"}]
    (secrets / "alertmanager_bearer").write_text("sa-token\n")
    seen.clear()
    r = runner.from_files(pack_dir / "pack.json", secrets, tmp_path / "state", "dry-run", io=AuthIO())
    assert r.firing() == [] and seen == [{"Authorization": "Bearer sa-token"}]


# ── the proposal queue survives a crash (R0.3, #9) ──────────────────────────────────────────────────────────

def test_intake_acks_only_what_it_recorded_and_a_replay_posts_no_second_card(tmp_path):
    from sre_core import proposals
    d = tmp_path / "queue"
    proposals.queue_to(d)({"action": "restart_container", "target": "searxng", "reason": "x",
                           "alertname": "SearxngDown", "fingerprint": "abcdef12"})
    r, _ = _runner(tmp_path, FakeIO())
    acked = []
    failing = lambda text, root, props: ""                                    # the chat server is down: no card
    r.intake(proposals.take(d), failing, acked.extend)
    assert acked == [] and len(proposals.take(d)) == 1                         # still queued, comes back
    chat = ChatServer(FakeIO())
    r.intake(proposals.take(d), chat.post, lambda ids: (acked.extend(ids), proposals.ack(d, ids)))
    assert len(chat.posts) == 1 and len(acked) == 1 and proposals.take(d) == []
    qid = acked[0]
    replay = [{"action": "restart_container", "target": "searxng", "queue_id": qid}]   # crash before the ack landed
    r.intake(replay, chat.post, acked.extend)
    assert len(chat.posts) == 1 and acked == [qid, qid]


# ── the security audit's findings (2026-12-25) ───────────────────────────────────────────────────────────────

def test_run_if_approved_never_trusts_its_input_and_runs_a_proposal_at_most_once(tmp_path):
    r, ran = _runner(tmp_path, FakeIO())
    p = _propose(r, level="APPROVE")
    r._mm = FakeMM(r, p, emoji="thumbsup")                                   # a reaction that is not an approval
    assert r.run_if_approved({"proposal": p, "post_id": POST})[0] == "wait" and not ran
    forged = {**p, "params": {"target": "searxng"}, "reason": "forged"}       # signature no longer matches
    r._mm = FakeMM(r, forged)
    status, detail = r.run_if_approved({"proposal": forged, "post_id": POST})
    assert status == "refused" and "signature" in detail and not ran
    r._mm = FakeMM(r, p)                                                       # really approved
    assert r.run_if_approved({"proposal": p, "post_id": POST})[0] == "executed" and ran == [p["id"]]
    r.limits = guards.Limits(per_target_hours=0, max_per_day=1000)                 # only the at-most-once guard is left
    status, detail = r.run_if_approved({"proposal": p, "post_id": POST})        # a replay, or a reset workflow
    assert status == "refused" and "runs at most once" in detail and ran == [p["id"]]


def test_an_approval_does_not_outlive_its_card(tmp_path):
    io = FakeIO()
    r, ran = _runner(tmp_path, io)
    p = _propose(r, level="APPROVE")
    r._mm = FakeMM(r, p)
    io.t = NOW + dt.timedelta(days=3)                                          # approved in time, a gate held it for days
    status, detail = r.run_if_approved({"proposal": p, "post_id": POST})
    assert status == "refused" and "lifetime ended" in detail and not ran


@pytest.mark.skipif(not shutil.which("ansible-playbook"), reason="ansible not installed")
def test_a_host_job_target_with_shell_syntax_is_refused_before_any_command(tmp_path):
    import os
    marker = tmp_path / "pwned"
    pb = ROOT / "ansible_collections" / "deftfolk" / "sre_core" / "playbooks" / "actions" / "restart_host_job.yml"
    out = subprocess.run([shutil.which("ansible-playbook"), str(pb), "--check", "-e", f"action_target=x$(touch {marker})"],
                         env={**os.environ, "ANSIBLE_LOCALHOST_WARNING": "False"}, capture_output=True, text=True, timeout=120)
    assert out.returncode != 0 and not marker.exists() and "launchd label" in out.stdout
