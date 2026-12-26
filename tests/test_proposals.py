"""Proposals from HolmesGPT through pause-mode frontend tools (docs/PLAN.md B4). Fake stream only."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import guards, proposals  # noqa: E402


@pytest.fixture
def cat(tmp_path):
    f = tmp_path / "catalog.json"
    f.write_text(json.dumps({"actions": {
        "restart_container": {"kind": "ansible_playbook", "summary": "restart one container", "targets": {
            "searxng": {"level": "APPROVE", "alerts": {"SearxngDown": {}}},
            "worker": {"level": "APPROVE"}}},                                   # owner-only: no alert
        "converge": {"kind": "ansible_playbook", "targets": {"sre": {"level": "APPROVE"}}}}}))
    return guards.load_catalog(f, None)


ALERT = {"labels": {"alertname": "SearxngDown"}, "fingerprint": "abcdef12"}
ARGS = {"target": "searxng", "reason": "searxng exited 137", "evidence": "deftfolk_ps: Exited (137)"}


def test_only_alert_triggerable_targets_become_tools(cat):
    tools = proposals.frontend_tools(cat)
    assert [t["name"] for t in tools] == ["propose_restart_container"]
    assert tools[0]["mode"] == "pause" and tools[0]["parameters"]["properties"]["target"]["enum"] == ["searxng"]
    assert tools[0]["parameters"]["additionalProperties"] is False


def test_an_mcp_action_is_not_also_a_propose_tool():
    cat = guards.Catalog({"resume_sandbox": {
        "kind": "holmes_resume",
        "mcp": {"tools": ["resources_create_or_update"], "match": "demo-agent"},
        "targets": {"demo-agent": {"level": "APPROVE", "alerts": {"SandboxSuspended": {}}}}},
        "restart_container": {"kind": "ansible_playbook", "targets": {
            "searxng": {"level": "APPROVE", "alerts": {"SearxngDown": {}}}}}})
    assert [t["name"] for t in proposals.frontend_tools(cat)] == ["propose_restart_container"]


def test_a_call_outside_the_schema_or_the_catalog_is_refused(cat):
    for name, args, why in (("restart_container", ARGS, "not a proposal tool"), ("propose_rm_rf", ARGS, "not a proposal tool"),
                            ("propose_restart_container", {**ARGS, "cmd": "x"}, "exactly target"),
                            ("propose_restart_container", {**ARGS, "target": "postgres"}, "not a target"),
                            ("propose_restart_container", {**ARGS, "target": "worker"}, "only be proposed by an owner"),
                            ("propose_restart_container", {**ARGS, "reason": "{}[]$`"}, "a reason is required")):
        with pytest.raises(proposals.ProposalError, match=why):
            proposals.tool_request(cat, name, args)


def test_decide_queues_only_a_grounded_first_proposal_that_fits_the_alert(cat, tmp_path):
    q, made = [], []
    msg = proposals.decide(cat, ALERT, "propose_restart_container", ARGS, 2, made, q.append)
    assert msg.startswith("QUEUED") and q[0]["fingerprint"] == "abcdef12" and q[0]["alertname"] == "SearxngDown"
    assert proposals.decide(cat, ALERT, "propose_restart_container", ARGS, 2, made, q.append).startswith("REFUSED: one proposal")
    assert "not grounded" in proposals.decide(cat, ALERT, "propose_restart_container", ARGS, 0, [], q.append)
    other = {"labels": {"alertname": "DiskFull"}, "fingerprint": "abcdef12"}
    assert "does not justify" in proposals.decide(cat, other, "propose_restart_container", ARGS, 2, [], q.append)
    stop = tmp_path / "disabled"
    stop.write_text("")
    assert "kill switch" in proposals.decide(cat, ALERT, "propose_restart_container", ARGS, 2, [], q.append,
                                             stops=[(stop, "the kill switch is on")])
    assert len(q) == 1


def test_sse_events_parse_holmes_stream():
    lines = ["event: tool_calling_result", 'data: {"tool_name": "x"}', "", "event: ai_answer_end", 'data: {"analysis": "a"}', ""]
    assert list(proposals.sse_events(lines)) == [("tool_calling_result", {"tool_name": "x"}), ("ai_answer_end", {"analysis": "a"})]


def test_investigate_pauses_on_a_proposal_answers_it_and_resumes(cat):
    rounds, q = [], []

    def send(body):
        rounds.append(body)
        if len(rounds) == 1:
            yield "tool_calling_result", {"tool_name": "deftfolk_ps", "result": {"status": "success"}}
            yield "approval_required", {"pending_frontend_tool_calls": [
                {"tool_call_id": "c1", "tool_name": "propose_restart_container", "arguments": ARGS}],
                "conversation_history": [{"role": "user", "content": "..."}]}
        else:
            yield "ai_answer_end", {"analysis": "Proposed a restart of searxng."}

    out = proposals.investigate("investigate", ALERT, cat, "default", send, q.append)
    assert out["outcome"] == "ok" and out["proposals"][0]["status"] == "queued" and len(q) == 1
    assert rounds[1]["frontend_tool_results"][0]["result"].startswith("QUEUED") and rounds[1]["ask"] == ""
    assert out["tool_names"] == ["deftfolk_ps"]


def test_a_length_cutoff_without_a_proposal_is_not_a_finished_investigation(cat):
    def cutoff(body):
        yield "tool_calling_result", {"tool_name": "resources_get", "result": {"status": "success"}}
        yield "ai_answer_end", {"analysis": "The model ended its turn without an answer (finish_reason: length)."}
    out = proposals.investigate("x", ALERT, cat, "m", cutoff, lambda r: None)
    assert out["outcome"] == "error" and out["tools_ok"] == 1 and out["proposals"] == []


def test_investigate_reports_errors_and_refuses_non_proposal_pauses(cat):
    def boom(body):
        yield "error", {"msg": "model unavailable"}
    assert proposals.investigate("x", ALERT, cat, "m", boom, lambda r: None)["outcome"] == "error"

    def other(body):
        yield "approval_required", {"pending_approvals": [{"tool": "bash"}], "pending_frontend_tool_calls": []}
    assert proposals.investigate("x", ALERT, cat, "m", other, lambda r: None)["outcome"] == "error"


def test_the_queue_keeps_order_drops_the_oldest_and_only_an_ack_empties_it(tmp_path):
    d = tmp_path / "proposals"
    queue = proposals.queue_to(d)
    for i in range(proposals.MAX_QUEUED + 3):
        queue({"n": i})
    got = proposals.take(d)
    assert len(got) == proposals.MAX_QUEUED and got[0]["n"] == 3 and got[-1]["n"] == proposals.MAX_QUEUED + 2
    assert all(proposals.QUEUE_ID.match(g["queue_id"]) for g in got)
    queue({"n": "late"})
    again = proposals.take(d)                       # never acked (the actuator crashed): every one comes back
    assert [g["queue_id"] for g in again[:-1]] == [g["queue_id"] for g in got] and again[-1]["n"] == "late"
    assert proposals.ack(d, [g["queue_id"] for g in again[:5]] + ["../../etc/passwd"]) == 5
    assert len(proposals.take(d)) == len(again) - 5
    proposals.ack(d, [g["queue_id"] for g in again])
    assert proposals.take(d) == [] and not list(d.iterdir())
