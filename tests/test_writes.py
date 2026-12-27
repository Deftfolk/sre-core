"""HolmesGPT's writes through its upstream tool approval: the stream, the paused turn, the card, the verdict and the
decisions the bridge sends back. No catalog: whatever upstream tool HolmesGPT paused on is what the approver sees."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sre_core.bridge.lib import writes  # noqa: E402

BOT, APPROVER, CHANNEL, POST = "b" * 26, "a" * 26, "c" * 26, "p" * 26
ALERT = {"fingerprint": "f00d", "labels": {"alertname": "SandboxControllerDown", "bad key!": "x"}}
PENDING = [{"tool_call_id": "call-1", "tool_name": "run_kubectl_command",
            "description": "kubectl rollout restart deployment/agent-sandbox-controller",
            "params": {"command": "kubectl rollout restart deployment/agent-sandbox-controller"}}]


def _stream(rounds):
    sent = []

    def send(body):
        sent.append(body)
        yield from rounds[len(sent) - 1]
    return send, sent


def test_an_investigation_streams_with_tool_approval_and_keeps_every_tool_call():
    send, sent = _stream([[
        ("tool_calling_result", {"tool_name": "pods_list", "result": {"status": "success", "params": {"ns": "x"},
                                                                       "data": "d" * 5000}}),
        ("tool_calling_result", {"tool_name": "prometheus_query", "result": {"status": "error", "error": "down"}}),
        ("ai_answer_end", {"analysis": "the controller has no ready replicas"})]])
    out = writes.investigate("p", ALERT, "m", send)
    assert sent[0] == {"ask": "p", "model": "m", "stream": True, "enable_tool_approval": True}   # no frontend tools
    assert out["outcome"] == "ok" and out["tools"] == 2 and out["tools_ok"] == 1 and out["pause"] is None
    assert out["tool_calls"][0] == {"tool_name": "pods_list", "params": {"ns": "x"}, "status": "success",
                                    "data": "d" * writes.MAX_TOOL_DATA}
    assert out["tool_calls"][1]["data"] == "down"


def test_a_write_pauses_the_turn_and_is_held_as_upstream_stated_it():
    send, _ = _stream([[
        ("tool_calling_result", {"tool_name": "resources_get", "result": {"status": "success"}}),
        ("approval_required", {"pending_approvals": PENDING, "conversation_history": [{"role": "system"}]})]])
    out = writes.investigate("p", ALERT, "m", send)
    held = out["pause"]
    assert out["outcome"] == "ok" and "paused before a write (run_kubectl_command)" in out["answer"]
    assert held["calls"] == [{"tool_call_id": "call-1", "tool_name": "run_kubectl_command",
                              "description": PENDING[0]["description"], "params": PENDING[0]["params"]}]
    assert held["conversation_history"] == [{"role": "system"}] and held["refused"] == ""
    assert held["alert"] == {"fingerprint": "f00d", "labels": {"alertname": "SandboxControllerDown"}}


def test_a_pause_without_a_write_and_a_stream_error_are_failures():
    send, _ = _stream([[("approval_required", {"pending_frontend_tool_calls": [{"tool_call_id": "x"}]})]])
    assert writes.investigate("p", ALERT, "m", send)["outcome"] == "error"
    send, _ = _stream([[("error", {"msg": "boom"})]])
    assert writes.investigate("p", ALERT, "m", send)["outcome"] == "error"


def test_an_answer_cut_at_the_output_limit_is_not_a_finished_investigation():
    send, _ = _stream([[("tool_calling_result", {"tool_name": "t", "result": {"status": "success"}}),
                        ("ai_answer_end", {"analysis": "half (finish_reason: length)"})]])
    assert writes.investigate("p", ALERT, "m", send)["outcome"] == "error"


def test_decisions_approve_every_call_only_on_approval_and_without_the_kill_switch():
    pause = writes.hold(ALERT, "m", [], PENDING + [{"tool_call_id": "call-2", "tool_name": "t"}])
    assert writes.decisions(pause, True) == [{"tool_call_id": "call-1", "approved": True},
                                             {"tool_call_id": "call-2", "approved": True}]
    denied = writes.decisions(pause, False)
    assert all(not d["approved"] and d["feedback"] == "denied by an approver" for d in denied)
    killed = writes.decisions(pause, True, "/etc/ops-agent/disabled")
    assert all(not d["approved"] and "kill switch" in d["feedback"] for d in killed)
    assert writes.hold(ALERT, "m", [], PENDING, "/x")["refused"].startswith("the kill switch")


def _post(pause, **over):
    return {"id": POST, "user_id": BOT, "channel_id": CHANNEL, "root_id": "", "edit_at": 0, "delete_at": 0,
            "message": pause["message"], "props": {pause["prop"]: "1"}, **over}


def test_the_card_states_each_tool_and_the_verdict_is_read_from_the_chat_server():
    text = writes.card_text(writes.hold(ALERT, "m", [], PENDING)["calls"])
    assert "`run_kubectl_command`: kubectl rollout restart" in text and "A deny wins" in text
    pause = {"message": text, "channel_id": CHANNEL, "prop": "sre_holmes_pause", "prop_value": "1"}
    ok = [{"post_id": POST, "user_id": APPROVER, "emoji_name": "white_check_mark"}]
    assert writes.card_verdict(_post(pause), ok, pause, {APPROVER}, BOT) == "approved"
    no = ok + [{"post_id": POST, "user_id": APPROVER, "emoji_name": "x"}]
    assert writes.card_verdict(_post(pause), no, pause, {APPROVER}, BOT) == "denied"            # a deny wins
    stranger = [{"post_id": POST, "user_id": "s" * 26, "emoji_name": "white_check_mark"}]
    assert writes.card_verdict(_post(pause), stranger, pause, {APPROVER}, BOT) == "pending"     # by account ID
    for over in ({"edit_at": 5}, {"root_id": "r" * 26}, {"user_id": "h" * 26}, {"message": "other"},
                 {"props": {"sre_holmes_pause": "1", "from_webhook": "true"}}, {"channel_id": "d" * 26}):
        assert writes.card_verdict(_post(pause, **over), ok, pause, {APPROVER}, BOT) == "invalid", over


def test_server_sent_events_parse():
    lines = [b"event: a", b'data: {"x": 1}', b"", "event: b", "data: not json", "", "event: c", 'data: {"y": 2}']
    assert list(writes.sse_events(lines)) == [("a", {"x": 1}), ("b", {}), ("c", {"y": 2})]


def test_the_card_states_the_exact_arguments_that_would_run():
    from sre_core.bridge.lib import writes
    text = writes.card_text([{"tool_name": "run_kubectl_command", "description": "restart",
                              "params": {"command": "rollout restart deployment/web -n shop"}}])
    assert "rollout restart deployment/web -n shop" in text and "run_kubectl_command" in text
