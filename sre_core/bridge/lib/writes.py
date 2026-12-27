"""HolmesGPT's writes, through its upstream tool approval, answered from the chat server.

HolmesGPT remediates with its own upstream tools (the Kubernetes Remediation MCP server, GitHub PRs, ...). A tool
that needs approval pauses the /api/chat stream with `approval_required` (`pending_approvals`); the client resumes
it with `tool_decisions`. The bridge is that client. It does not choose tools and keeps no catalog:

- `investigate` streams one investigation with `enable_tool_approval: true` and returns the paused turn (`hold`)
  when HolmesGPT stops before a write. It also keeps every tool call it saw, so the record holds the evidence.
- `card_text` is the exact card an approver reads; `card_verdict` reads the decision from the post and reactions
  the caller just re-read from the chat server (the bot's own unedited, top-level, non-webhook post; approvers by
  account ID; a deny wins).
- `decisions` turns the verdict into HolmesGPT's `tool_decisions`: every call approved only on an approval and
  while no kill switch is present; otherwise every call is denied.

Standard library only.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Iterable, Iterator

MAX_ROUNDS = 5                  # default; the bridge passes the pack's settings.max_write_rounds
TOOL_OK = {"success", "no_data", "ok", "SUCCESS"}
APPROVE_EMOJI = frozenset({"white_check_mark", "heavy_check_mark", "ballot_box_with_check"})
DENY_EMOJI = "x"
MAX_TOOL_DATA = 4000
_TEXT_DROP = re.compile(r"[^A-Za-z0-9 .,:;()'/+&?!_=#%<>@\-–—\[\]{}\"*]")
_LABEL_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")


def clean_text(v: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", _TEXT_DROP.sub(" ", str(v or ""))).strip()[:limit]


def sse_events(lines: Iterable[Any]) -> Iterator[tuple[str, dict]]:
    """(event, data) pairs from a text/event-stream body."""
    event, data = "", []

    def emit() -> tuple[str, dict]:
        try:
            payload = json.loads("\n".join(data) or "{}")
        except ValueError:
            payload = {}
        return event, payload if isinstance(payload, dict) else {}
    for raw in lines:
        line = (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw).rstrip("\r\n")
        if not line:
            if event:
                yield emit()
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    if event:
        yield emit()


def _labels(alert: dict[str, Any]) -> dict[str, str]:
    raw = alert.get("labels") if isinstance(alert.get("labels"), dict) else {}
    return {k: str(v)[:200] for k, v in list(raw.items())[:32] if isinstance(k, str) and _LABEL_NAME.match(k)}


def hold(alert: dict[str, Any], model: str, history: Any, approvals: list[dict], killed: str = "") -> dict[str, Any]:
    """The paused turn the bridge stores until an approver decides: each pending call as HolmesGPT stated it."""
    calls = []
    for item in approvals:
        if not isinstance(item, dict) or not item.get("tool_call_id"):
            continue
        params = item.get("params") if isinstance(item.get("params"), dict) else {}
        calls.append({"tool_call_id": str(item["tool_call_id"]), "tool_name": clean_text(item.get("tool_name"), 120),
                      "description": clean_text(item.get("description"), 500), "params": params})
    return {"model": model, "conversation_history": history if isinstance(history, list) else [], "calls": calls,
            "alert": {"fingerprint": str(alert.get("fingerprint") or ""), "labels": _labels(alert)},
            "refused": f"the kill switch is present ({killed})" if killed else ""}


def card_text(calls: list[dict[str, Any]]) -> str:
    """The exact words the card posts. The verdict requires the re-read post to still be this text."""
    # upstream decides which tools need approval: a write (run_kubectl_command), but also some reads (a web fetch)
    lines = [":warning: **Approval requested:** HolmesGPT paused before running a tool that needs approval. Nothing has run."]
    for call in calls:
        desc = call.get("description") or ""
        lines.append(f"- `{call.get('tool_name') or 'tool'}`: {desc}".rstrip(": ").rstrip())
        args = clean_text(json.dumps(call.get("params") or {}, sort_keys=True), 600)
        if args and args != "{}":
            lines.append(f"  arguments: `{args.replace('`', ' ')}`")         # exactly what would run
    lines.append("")
    lines.append("**Approvers:** react :white_check_mark: to run it or :x: to deny. A deny wins.")
    return "\n".join(lines)


def _touched(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def card_verdict(post: dict[str, Any], reactions: Any, pause: dict[str, Any], approver_ids: Iterable[str],
                 bot_id: str) -> str:
    """approved | denied | pending | invalid, from the chat server's post and its reactions.

    A deny from an approver wins. The websocket event is not an input: the caller passes what it just re-read.
    """
    message = str(pause.get("message") or "")
    channel = str(pause.get("channel_id") or "")
    prop = str(pause.get("prop") or "")
    props = post.get("props") if isinstance(post.get("props"), dict) else {}
    post_id = str(post.get("id") or "")
    if (not message or not channel or not bot_id or not prop or post.get("user_id") != bot_id
            or props.get(prop) != pause.get("prop_value") or str(props.get("from_webhook") or "").lower() == "true"
            or str(post.get("message") or "") != message or post.get("channel_id") != channel or post.get("root_id")
            or _touched(post.get("edit_at")) or _touched(post.get("delete_at"))):
        return "invalid"
    allowed = {str(uid) for uid in approver_ids}
    mine = [r for r in reactions or [] if isinstance(r, dict) and not _touched(r.get("delete_at"))
            and str(r.get("user_id") or "") in allowed and str(r.get("post_id") or post_id) == post_id]
    if any(r.get("emoji_name") == DENY_EMOJI for r in mine):
        return "denied"
    if any(r.get("emoji_name") in APPROVE_EMOJI for r in mine):
        return "approved"
    return "pending"


def decisions(pause: dict[str, Any], approved: bool, killed: str = "") -> list[dict[str, Any]]:
    """HolmesGPT's tool_decisions for one paused turn: all approved, or (denied, kill switch) all denied."""
    ok = bool(approved and not killed)
    why = "" if ok else (f"the kill switch is present ({killed})" if killed else "denied by an approver")
    out = []
    for call in pause.get("calls") or []:
        if isinstance(call, dict) and call.get("tool_call_id"):
            item: dict[str, Any] = {"tool_call_id": str(call["tool_call_id"]), "approved": ok}
            if not ok:
                item["feedback"] = why
            out.append(item)
    return out


def _tool_call(data: dict[str, Any]) -> dict[str, Any]:
    result = data.get("result") if isinstance(data.get("result"), dict) else {}
    return {"tool_name": str(data.get("tool_name") or data.get("name") or ""),
            "params": result.get("params") or data.get("params"),
            "status": str(result.get("status") or ""),
            "data": str(result.get("data") or result.get("error") or "")[:MAX_TOOL_DATA]}


def investigate(prompt: str, alert: dict[str, Any], model: str, send: Callable[[dict], Iterator[tuple[str, dict]]],
                killed: str = "", clean: Callable[[str], str] = str, max_rounds: int = MAX_ROUNDS) -> dict[str, Any]:
    """One streamed investigation with HolmesGPT's tool approval on. Result: outcome ok|ungrounded|error, answer,
    tools, tools_ok, tool_calls (every call seen, for the record), seconds, and pause when HolmesGPT stopped before
    a write."""
    started = time.monotonic()
    body: dict[str, Any] = {"ask": prompt, "model": model, "stream": True, "enable_tool_approval": True}
    calls: list[dict[str, Any]] = []
    answer, held = None, None
    try:
        for _ in range(max_rounds):
            paused = None
            for event, data in send(body):
                if event == "tool_calling_result":
                    calls.append(_tool_call(data))
                elif event == "approval_required":
                    paused = data
                    break
                elif event == "ai_answer_end":
                    answer = str(data.get("analysis") or "")
                    break
                elif event == "error":
                    raise ValueError(str(data.get("msg") or data.get("description") or "stream error")[:200])
            if paused is None:
                break
            approvals = [a for a in paused.get("pending_approvals") or [] if isinstance(a, dict)]
            if not approvals:
                raise ValueError("HolmesGPT paused for something other than a write")
            held = hold(alert, model, paused.get("conversation_history") or [], approvals, killed)
            names = ", ".join(c["tool_name"] for c in held["calls"] if c["tool_name"])
            answer = f"HolmesGPT paused before a write ({names}). Nothing has run."
            break
    except (OSError, TimeoutError, ValueError) as exc:
        return {"outcome": "error", "answer": f"_HolmesGPT failed ({getattr(exc, 'code', None) or type(exc).__name__})._",
                "tools": len(calls), "tools_ok": sum(c["status"] in TOOL_OK for c in calls), "tool_calls": calls,
                "seconds": round(time.monotonic() - started)}
    ok = sum(c["status"] in TOOL_OK for c in calls)
    answer = clean(answer or "") or "_(no answer)_"
    # A model that stops at its output limit has not finished: the bridge would otherwise store it as done.
    truncated = "finish_reason: length" in answer or "finish_reason: max_tokens" in answer
    outcome = "error" if truncated and not held else ("ok" if ok or held else "ungrounded")   # a write request is an answer
    return {"outcome": outcome, "answer": answer, "tools": len(calls), "tools_ok": ok, "tool_calls": calls,
            "seconds": round(time.monotonic() - started), "pause": held}
