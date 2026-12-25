"""sre-core's test suite, written for a real product: Deftfolk's SRE agent. It imports only the core
(sre_core.pack, sre_core.cards, sre_core.actuator) and a Deftfolk pack and catalog built with it.

Pure Python: no podman, no network, no chat server (fakes)."""

from __future__ import annotations

import datetime as dt
import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PACK = ROOT / "tests" / "fixtures" / "deftfolk-pack.json"
_NAMES = {"sre_pack": "sre_core.pack", "sre_cards": "sre_core.cards", "sre_actuator": "sre_core.actuator"}


def _mod(name: str):
    return importlib.import_module(_NAMES[name])


# ── Deftfolk's catalog, written only with the core (as Deftfolk's product layer would be) ────────────────────

CONTAINERS = frozenset({"searxng", "temporal-ui", "hermes", "worker", "temporal", "mattermost"})
NEVER = frozenset({"postgres", "deftfolk-postgres", "deftfolk-mm-db", "deftfolk-mm-data", "deftfolk-hermes-data",
                   "deftfolk-temporal-data", "deftfolk-sre-data", "deftfolk-openshell"})
KEY = b"deftfolk-test-key-" + b"k" * 24
NOW = dt.datetime(2026, 12, 26, 15, 0, tzinfo=dt.timezone.utc)
OWNER, BOT, POST, CHANNEL = "o" * 26, "b" * 26, "p" * 26, "c" * 26


class Cards:
    """Deftfolk's catalog module, the shape the core's actuator takes (`cards`)."""

    def __init__(self) -> None:
        core = _mod("sre_cards")
        self.core = core
        self.PROPOSAL_TTL_MINUTES = 30
        self.DENY_EMOJI = core.DENY_EMOJI
        self.ID_RE, self.parse_ts, self.stamp = core.ID_RE, core.parse_ts, core.stamp
        self.signer = core.Signer(_mod("sre_pack").load(PACK)["id"])
        self.catalog = core.Catalog(
            {
                "restart_container": core.ActionSpec(
                    core.workload_restart(CONTAINERS, NEVER, param="target", policy_key="targets",
                                          policy_source="deploy/sre/actions.json",
                                          never_why="holds data and is never restarted by an action"),
                    lambda p: f"restart container `{(p.get('params') or {}).get('target')}` of pod deftfolk"),
                "pause_cron": core.ActionSpec(
                    core.fixed_param("job", "crew/brief", policy_source="deploy/sre/actions.json", policy_key="jobs"),
                    lambda p: "pause the crew/brief cron job", "double_vertical_bar"),
            },
            policy_source="deploy/sre/actions.json",
        )
        self.ACTIONS = self.catalog.names

    def verify_proposal(self, key, p):
        return self.signer.verify_proposal(key, p)

    def describe(self, p):
        return self.catalog.describe(p)

    def approve_emoji(self, action):
        return self.catalog.approve_emoji(action)

    def validate(self, action, params, policy=None):
        return self.catalog.validate(action, params, policy)

    def propose(self, action="restart_container", params=None, requested_by="host-cli", now=NOW):
        return self.core.new_proposal(KEY, self.signer, self.catalog, action, params or {"target": "searxng"},
                                      "SearxngDown for 10 min", None, requested_by, now, self.PROPOSAL_TTL_MINUTES)


@pytest.fixture
def cards() -> Cards:
    return Cards()


# ── the pack ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_loader_takes_a_second_products_pack():
    pack = _mod("sre_pack").load(PACK)
    assert pack["id"] == "deftfolk-sre" and pack["observer"]["pods"] == ("deftfolk", "deftfolk-sre")
    assert pack["routing"]["delegated_teams"] == ("crew",)


def test_the_signature_domain_is_derived_from_the_pack_id_and_matches_deftfolks_own(cards):
    """Deftfolk's bridge signs with b"deftfolk-sre-action-proposal-v1\\n" (deploy/sre/bridge/sre_actions.py DOMAIN):
    the core derives the same domain from the pack id, so the two converge without a re-key."""
    assert cards.signer.proposal_domain == b"deftfolk-sre-action-proposal-v1\n"
    other = _mod("sre_cards").Signer("other-product")
    p = cards.propose()
    assert cards.verify_proposal(KEY, p) and not other.verify_proposal(KEY, p)     # products never cross-verify


# ── cards ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_catalog_validates_and_refuses_with_the_products_words(cards):
    PolicyError = cards.core.PolicyError
    assert cards.validate("restart_container", {"target": "searxng"}) == {"target": "searxng"}
    for params, why in (({"target": "deftfolk-postgres"}, "holds data"), ({"target": "nope"}, "not restartable"),
                        ({}, "exactly one param: target")):
        with pytest.raises(PolicyError, match=why):
            cards.validate("restart_container", params)
    with pytest.raises(PolicyError, match="not allow-listed"):
        cards.validate("drop_database", {})
    with pytest.raises(PolicyError, match="not enabled in deploy/sre/actions.json"):
        cards.validate("pause_cron", {"job": "crew/brief"}, {"restart_container": {"targets": ["searxng"]}})
    with pytest.raises(PolicyError, match="not in deploy/sre/actions.json restart_container.targets"):
        cards.validate("restart_container", {"target": "hermes"}, {"restart_container": {"targets": ["searxng"]}})


def test_proposals_are_signed_single_purpose_and_expire(cards):
    p = cards.propose()
    assert cards.core.ID_RE.match(p["id"]) and cards.verify_proposal(KEY, p)
    assert p["expires_at"] == cards.core.stamp(NOW + dt.timedelta(minutes=30))
    tampered = {**p, "params": {"target": "worker"}}
    assert not cards.verify_proposal(KEY, tampered) and not cards.verify_proposal(b"", p)
    assert not cards.core.expired(p, NOW) and cards.core.expired(p, NOW + dt.timedelta(minutes=30))
    with pytest.raises(cards.core.PolicyError, match="no HMAC key"):
        cards.core.new_proposal(b"", cards.signer, cards.catalog, "restart_container", {"target": "searxng"}, "",
                                None, "host-cli", NOW, 30)
    with pytest.raises(cards.core.PolicyError, match="requested_by"):
        cards.propose(requested_by="someone")


def test_each_action_names_its_own_approve_reaction(cards):
    assert cards.approve_emoji("restart_container") == "white_check_mark"
    assert cards.approve_emoji("pause_cron") == "double_vertical_bar"
    assert cards.catalog.reaction_emoji() == {"white_check_mark", "x", "double_vertical_bar"}


# ── the approval, read from the chat server ──────────────────────────────────────────────────────────────────

def _card(cards, p) -> str:
    return (f":warning: **Action proposed:** {cards.describe(p)}\nReason: x\n"
            f"**Approvers:** react :{cards.approve_emoji(p['action'])}: to approve or :x: to deny.")


class FakeMM:
    def __init__(self, post, reactions):
        self.post, self.reactions = post, reactions

    def bot_id(self):
        return BOT

    def get(self, path):
        return self.reactions if path.endswith("/reactions") else self.post


def _ms(t):
    return int(t.timestamp() * 1000)


def _post(cards, p, **over):
    post = {"id": POST, "user_id": BOT, "channel_id": CHANNEL, "root_id": "", "edit_at": 0, "delete_at": 0,
            "create_at": _ms(NOW + dt.timedelta(seconds=2)), "message": _card(cards, p),
            "props": {"sre_proposal_id": p["id"]}}
    post.update(over)
    return post


def _reaction(emoji="white_check_mark", user=OWNER, minutes=3):
    return {"post_id": POST, "user_id": user, "emoji_name": emoji, "delete_at": 0,
            "create_at": _ms(NOW + dt.timedelta(minutes=minutes))}


CFG = {"approver_ids": [OWNER], "decisions_channel_id": CHANNEL}


def _decide(cards, p, post, reactions, now=NOW + dt.timedelta(minutes=5)):
    act = _mod("sre_actuator")
    return act.mm_decision(FakeMM(post, reactions), CFG, p, POST, now, cards, act.Texts(channel="#decisions"))


def test_an_owners_reaction_on_the_bots_unedited_card_approves(cards):
    p = cards.propose()
    d = _decide(cards, p, _post(cards, p), [_reaction()])
    assert d.state == "approved" and d.by == OWNER


@pytest.mark.parametrize("over,why", [
    ({"user_id": "m" * 26}, "not made by the bot"),
    ({"props": {"sre_proposal_id": "act-" + "0" * 16}}, "does not carry this proposal"),
    ({"props": {"from_webhook": "true"}}, "incoming webhook"),
    ({"edit_at": 1}, "edited or deleted"),
    ({"root_id": "r" * 26}, "not a top-level #decisions post"),
    ({"message": ":warning: **Action proposed:** restart container `worker` of pod deftfolk\n"}, "does not state the signed action"),
])
def test_anything_but_the_bots_own_card_is_refused(cards, over, why):
    p = cards.propose()
    post = _post(cards, p)
    post.update(over)
    if "props" in over and "sre_proposal_id" not in over["props"]:
        post["props"] = {**over["props"], "sre_proposal_id": p["id"]}
    d = _decide(cards, p, post, [_reaction()])
    assert d.state == "invalid" and why in d.why, d.why


def test_deny_wins_wrong_emoji_waits_and_silence_expires(cards):
    p = cards.propose()
    assert _decide(cards, p, _post(cards, p), [_reaction(), _reaction("x", minutes=4)]).state == "denied"
    q = cards.propose("pause_cron", {"job": "crew/brief"})
    d = _decide(cards, q, _post(cards, q), [_reaction("white_check_mark")])
    assert d.state == "pending" and ":double_vertical_bar:" in d.why          # ✅ never approves a pause here
    assert _decide(cards, p, _post(cards, p), [], now=NOW + dt.timedelta(minutes=31)).state == "expired"


def test_two_person_rule_once_there_are_two_approvers(cards):
    p = cards.propose(requested_by=OWNER)
    act = _mod("sre_actuator")
    cfg = {**CFG, "approver_ids": [OWNER, "t" * 26]}
    d = act.mm_decision(FakeMM(_post(cards, p), [_reaction()]), cfg, p, POST, NOW + dt.timedelta(minutes=5), cards,
                        act.Texts())
    assert d.state == "pending"                                              # the requester's own ✅ does not count


# ── the cycle: at most once, outcomes back to the bridge, fail closed ───────────────────────────────────────

class FakeBridge:
    def __init__(self, pairs):
        self.pairs, self.outcomes = pairs, []

    def export(self):
        return self.pairs

    def outcome(self, o):
        self.outcomes.append(o)
        return True


class FakeIO:
    def __init__(self):
        self.t = NOW + dt.timedelta(minutes=5)

    def now(self):
        return self.t


def _cycle(cards, tmp_path, pairs, mm, executor, mode="execute"):
    act = _mod("sre_actuator")

    def check(pair, cfg, key, now, gates, mm_):
        verdict, why, d = act.approval(pair, cfg, key, now, mm_, cards, act.Texts(channel="#decisions"))
        return ("execute", "gates open", d) if verdict == "approved" else (verdict, why, d)

    def save(path, st):
        path.write_text(json.dumps(st))

    bridge = FakeBridge(pairs)
    report = act.cycle(FakeIO(), bridge=bridge, gates=None, cfg={**CFG, "mode": mode}, key=KEY, state_dir=tmp_path,
                       mm=mm, check=check, executor=executor, describe=cards.describe,
                       policy_source="deploy/sre/actions.json", save=save)
    return report, bridge


def test_an_approved_action_runs_exactly_once_and_its_outcome_reaches_the_bridge(cards, tmp_path):
    p = cards.propose()
    mm = FakeMM(_post(cards, p), [_reaction()])
    ran = []

    def executor(io, gates, cfg, state_dir, prop, decided):
        ran.append((prop["id"], decided["decided_by"]))
        return "executed", "deftfolk-searxng Running again"

    report, bridge = _cycle(cards, tmp_path, [{"proposal": p, "post_id": POST}], mm, executor)
    assert ran == [(p["id"], OWNER)] and "executed" in report[0]
    assert bridge.outcomes and bridge.outcomes[0]["status"] == "executed" and bridge.outcomes[0]["approved_by"] == OWNER
    _cycle(cards, tmp_path, [{"proposal": p, "post_id": POST}], mm, executor)
    assert len(ran) == 1                                                     # never twice
    audit = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [a["event"] for a in audit] == ["started", "executed"]


def test_a_crash_mid_action_is_reported_interrupted_and_never_rerun(cards, tmp_path):
    p = cards.propose()
    (tmp_path / "state.json").write_text(json.dumps({"done": {p["id"]: {"status": "started", "at": "x"}},
                                                     "waiting": {}, "outbox": []}))
    ran = []
    _, bridge = _cycle(cards, tmp_path, [{"proposal": p, "post_id": POST}], FakeMM(_post(cards, p), [_reaction()]),
                       lambda *a: ran.append(1) or ("executed", ""))
    assert not ran and bridge.outcomes[0]["status"] == "interrupted"


def test_dry_run_mode_never_executes_and_an_unreadable_ledger_stops_the_cycle(cards, tmp_path):
    p = cards.propose()
    report, _ = _cycle(cards, tmp_path, [{"proposal": p, "post_id": POST}], FakeMM(_post(cards, p), [_reaction()]),
                       lambda *a: pytest.fail("executed in dry-run"), mode="dry-run")
    assert "DRY-RUN (deploy/sre/actions.json mode)" in report[0]
    (tmp_path / "state.json").write_text("{not json")
    with pytest.raises(_mod("sre_actuator").LedgerUnreadable):
        _cycle(cards, tmp_path, [], None, lambda *a: ("executed", ""))


# ── the generic restart executor ─────────────────────────────────────────────────────────────────────────────

class ScriptIO:
    def __init__(self, answers):
        self.answers, self.cmds = answers, []

    def run(self, argv, **kw):
        import subprocess
        self.cmds.append(" ".join(map(str, argv)))
        for key, (rc, out) in self.answers.items():
            if key in self.cmds[-1]:
                return subprocess.CompletedProcess(argv, rc, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def sleep(self, s):
        pass


def test_restart_workload_holds_the_deploy_lock_and_restarts_a_sandbox_and_its_running_pod(tmp_path):
    act = _mod("sre_actuator")
    listing = json.dumps({"sandboxes": [{"name": "hermes", "workspace": "default"}, {"name": "holmesgpt", "workspace": "sre"}]})
    io = ScriptIO({"sandbox list": (0, listing), "sandbox get": (0, "Phase: Ready"), "pod inspect": (0, "Running")})
    status, detail = act.restart_workload(io, tmp_path / "deploy_lock.py", tmp_path / "deploy.lock", "hermes", "act-1",
                                          0, frozenset({"hermes"}), tmp_path / "os")
    assert status == "executed" and "Ready again" in detail and "Running again" in detail
    assert "acquire" in io.cmds[0] and "release" in io.cmds[-1]
    assert any("sandbox stop hermes --workspace default" in c for c in io.cmds)        # its own workspace, not `sre`
    twin = json.dumps({"sandboxes": [{"name": "hermes", "workspace": "default"}, {"name": "hermes", "workspace": "sre"}]})
    io = ScriptIO({"sandbox list": (0, twin)})
    status, detail = act.restart_workload(io, tmp_path / "l.py", tmp_path / "l", "hermes", "act-3", 0, frozenset({"hermes"}),
                                          tmp_path / "os")
    assert status == "failed" and "ambiguous" in detail and not any("sandbox stop" in c for c in io.cmds)
    io = ScriptIO({"acquire": (1, "held by a deploy")})
    assert act.restart_workload(io, tmp_path / "l.py", tmp_path / "l", "worker", "act-2", 0, frozenset(),
                                tmp_path / "os")[0] == "failed"


def test_this_suite_uses_only_the_core():
    text = Path(__file__).read_text()
    assert set(_NAMES.values()) == {"sre_core.pack", "sre_core.cards", "sre_core.actuator"}
    imports = [ln.split()[1] for ln in text.splitlines() if ln.startswith(("import ", "from "))]
    assert all(m.split(".")[0] in {"__future__", "datetime", "importlib", "json", "sys", "pathlib", "pytest", "subprocess"}
               for m in imports), imports
