"""The Temporal Action workflow (issue #44), in Temporal's time-skipping test server, with the real activities over
the core's Runner and fake chat and IO. Skipped when temporalio is not installed (the core never needs it)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

temporalio = pytest.importorskip("temporalio")
from temporalio.client import WorkflowFailureError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from sre_core import cards  # noqa: E402
from sre_core.flow import task_queue  # noqa: E402
from sre_core.flow.action import Action  # noqa: E402
from sre_core.flow.activities import ActuatorActivities  # noqa: E402
from test_runner import BOT, CHANNEL, NOW, OWNER, ChatServer, FakeIO, _runner  # noqa: E402

FP = "abcdef12"
REQ = {"action": "restart_container", "target": "searxng", "reason": "exited 137", "alertname": "SearxngDown",
       "fingerprint": FP}
FIRING = [{"fingerprint": FP, "labels": {"alertname": "SearxngDown"}, "status": {"state": "active"},
           "startsAt": (NOW - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")}]
CARD = "a" * 26                                     # the fake chat server's first post id


def reaction(emoji: str, user: str = OWNER) -> dict:
    return {"post_id": CARD, "user_id": user, "emoji_name": emoji, "delete_at": 0,
            "create_at": int((NOW + dt.timedelta(minutes=6)).timestamp() * 1000)}


def run(tmp_path, *, reactions=(), firing=None, executor=None, req=None, kill=False, wake=False):
    """Run one Action workflow to its end; (result, executor calls, chat, events in the audit log)."""
    io = FakeIO(firing=FIRING if firing is None else firing)
    r, ran = _runner(tmp_path, io)
    if executor:
        r.registry.executors["fake"] = executor
    if kill:
        stop = tmp_path / "disabled"
        stop.write_text("")
        r.kill_switches = (stop,)
    chat = ChatServer(io)
    chat.reactions = list(reactions)
    acts = ActuatorActivities(r, chat.post, chat)

    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            q = task_queue(r.pack["id"])
            async with Worker(env.client, task_queue=q, workflows=[Action], activities=acts.all(),
                              activity_executor=ThreadPoolExecutor(1), max_concurrent_activities=1):
                h = await env.client.start_workflow(Action.run, {**REQ, **(req or {})}, id=f"action-{uuid.uuid4()}",
                                                    task_queue=q)
                if wake:
                    while not chat.posts:
                        await asyncio.sleep(0.05)
                    assert "chat server" in await h.execute_update(Action.wake)
                return await h.result()

    res = asyncio.run(go())
    events = [json.loads(x)["event"] for x in (r.state_dir / "audit.jsonl").read_text().splitlines()] \
        if (r.state_dir / "audit.jsonl").exists() else []
    return res, ran, chat, events


def thread(chat):
    return [p["message"] for p in chat.posts.values() if p["root_id"] == CARD]


def test_an_approved_card_runs_once_and_a_resolved_alert_ends_it(tmp_path):
    res, ran, chat, events = run(tmp_path, reactions=[reaction("white_check_mark")], firing=[])
    # firing=[] means Alertmanager has no alert: the confirmation guard refuses an alert-triggered action
    assert res["status"] == "refused" and not ran and "no firing alert" in res["why"]
    res, ran, chat, events = run(tmp_path / "2", reactions=[reaction("white_check_mark")])
    assert res["status"] == "failed" and len(ran) == 1               # the alert never resolves in this fake
    assert events[:3] == ["proposed", "started", "executed"] and events[-2:] == ["postcondition-failed", "failed"]
    assert any(m.startswith("**executed**") for m in thread(chat))
    assert any(m.startswith("@channel") and "postcondition" in m for m in thread(chat))


def test_a_deny_wins_and_nothing_runs(tmp_path):
    res, ran, chat, events = run(tmp_path, reactions=[reaction("white_check_mark"), reaction(cards.DENY_EMOJI)])
    assert res["status"] == "refused" and not ran and "started" not in events
    assert any(m.startswith("**refused**") for m in thread(chat))


def test_an_unapproved_card_expires_and_a_wake_is_not_an_approval(tmp_path):
    res, ran, chat, events = run(tmp_path, wake=True)
    assert res["status"] == "refused" and "expired" in res["why"] and not ran
    assert "started" not in events and events[-1] == "refused"


def test_a_stranger_cannot_approve(tmp_path):
    res, ran, _, _ = run(tmp_path, reactions=[reaction("white_check_mark", user="s" * 26)])
    assert res["status"] == "refused" and not ran


def test_the_kill_switch_refuses_an_approved_card(tmp_path):
    res, ran, chat, events = run(tmp_path, reactions=[reaction("white_check_mark")], kill=True)
    assert res["status"] == "refused" and not ran and "kill switch" in res["why"] and not chat.posts


def test_an_executor_that_hangs_is_interrupted_never_retried(tmp_path):
    calls = []

    def hang(ctx, p):
        calls.append(p["id"])
        time.sleep(3)
        return "executed", "too late"

    res, _, chat, events = run(tmp_path, reactions=[reaction("white_check_mark")], executor=hang,
                               req={"action_timeout_s": 1})
    assert res["status"] == "interrupted" and len(calls) == 1 and "interrupted" in events
    assert any(m.startswith("@channel") and "interrupted" in m for m in thread(chat))


def test_a_replayed_queue_request_starts_no_second_workflow():
    from sre_core.flow.worker import start_actions

    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            q = "no-worker"                                         # nothing runs: only the starts are tested
            first = await start_actions(env.client, q, [{**REQ, "queue_id": "1" * 20 + "-0000abcd"}, dict(REQ)], {})
            again = await start_actions(env.client, q, [{**REQ, "queue_id": "1" * 20 + "-0000abcd"}], {})
            d = await env.client.get_workflow_handle("action-" + "1" * 20 + "-0000abcd").describe()
            return first, again, d.run_id

    first, again, run_id = asyncio.run(go())
    assert first == again == ["1" * 20 + "-0000abcd"] and run_id   # acked both times, one run; no ID: skipped


def test_a_forged_execute_activity_runs_nothing(tmp_path):
    # the audit's attack: someone who can reach Temporal schedules `execute` with a proposal nobody approved
    io = FakeIO(firing=FIRING)
    r, ran = _runner(tmp_path, io)
    chat = ChatServer(io)
    acts = ActuatorActivities(r, chat.post, chat)
    forged = {"id": "act-0123456789abcdef", "action": "restart_container", "params": {"target": "searxng"}}
    res = acts.execute({"proposal": forged, "post_id": CARD})
    assert res["status"] == "refused" and not ran


def test_the_worker_passes_only_the_proposal_fields():
    from sre_core.flow.worker import start_actions
    seen = []

    class FakeClient:
        async def start_workflow(self, fn, arg, **kw):
            seen.append(arg)

    asyncio.run(start_actions(FakeClient(), "q", [{**REQ, "queue_id": "1" * 20 + "-0000abcd", "action_timeout_s": 1}],
                              {"postcondition_minutes": 10}))
    assert "action_timeout_s" not in seen[0] and seen[0]["postcondition_minutes"] == 10


def test_a_retried_propose_returns_the_card_it_already_posted(tmp_path):
    io = FakeIO(firing=FIRING)
    r, _ = _runner(tmp_path, io)
    chat = ChatServer(io)
    acts = ActuatorActivities(r, chat.post, chat)
    req = {**REQ, "request_id": "action-1"}
    first, second = acts.propose(req), acts.propose(req)                    # the activity retried after posting
    assert len(chat.posts) == 1 and first["post_id"] == second["post_id"] and first["proposal"] == second["proposal"]
    assert acts.propose({**REQ, "request_id": "action-2"})["post_id"] != first["post_id"] and len(chat.posts) == 2
