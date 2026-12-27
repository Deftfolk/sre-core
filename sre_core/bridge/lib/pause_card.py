"""A HolmesGPT write pause, posted as one top-level card and resumed from a re-read reaction.

HolmesGPT's upstream tool approval pauses before a write. The bridge posts the paused calls as a card in the decisions
channel. A reaction on the websocket only wakes this up: the post and its reactions are read again from the chat
server, an approver's check mark (by account ID) approves, a cross from any approver denies and wins, and
tool_decisions go out once, after the pause file has been claimed. The kill switch denies every write.
"""

from __future__ import annotations

from typing import Any, Callable

from . import common, llm, paging, writes
from . import config as cfg


def _prop() -> str:
    return f"{cfg.PROP_PREFIX}_holmes_pause"


def _resume(pause: dict[str, Any], decisions: list[dict[str, Any]]) -> str:
    history = pause.get("conversation_history") if isinstance(pause.get("conversation_history"), list) else []
    if not history or not decisions:
        raise ValueError("the paused turn cannot be resumed")
    return llm.resume(history, str(pause.get("model") or llm.holmes_model()), decisions)


def _deny(pause: dict[str, Any], why: str) -> dict[str, Any]:
    try:
        answer = _resume(pause, writes.decisions(pause, False, cfg.killed()))
    except (OSError, TimeoutError, ValueError) as exc:
        common.log(f"holmes pause deny failed: {type(exc).__name__}")
        return {"state": "error", "detail": why}
    return {"state": "refused", "detail": why, "answer": answer}


def settle(pause: dict[str, Any]) -> dict[str, Any]:
    """Post the card for an approver. Denied at once while the kill switch is present or nobody can approve."""
    calls = [c for c in pause.get("calls") or [] if isinstance(c, dict)]
    if not calls:
        return {"state": "error", "detail": "pause had no tool call"}
    stop = cfg.killed()
    if stop:
        return _deny(pause, f"the kill switch is present ({stop}), so the write was denied")
    if not cfg.approvals_on():
        return _deny(pause, "no approver is configured, so the write was denied")
    text = writes.card_text(calls)
    prop = _prop()
    try:
        channel_id = paging._channel_id(cfg.DECISIONS_CHANNEL)
        result = common.http_json("POST", f"{cfg.MM_URL}/api/v4/posts", cfg.MM_BOT_TOKEN, {
            "channel_id": channel_id, "message": text, "props": {prop: "1"}})
    except (OSError, TimeoutError, ValueError, KeyError) as exc:
        common.log(f"holmes pause card failed: {getattr(exc, 'code', type(exc).__name__)}")
        return _deny(pause, "the approval card could not be posted")
    post_id = str(result.get("id") or "") if isinstance(result, dict) else ""
    if not cfg.MM_ID.match(post_id):
        return _deny(pause, "the approval card was not stored")
    saved = {**pause, "message": text, "channel_id": str(result.get("channel_id") or channel_id),
             "prop": prop, "prop_value": "1", "state": "pending"}
    try:
        llm.save_pause(post_id, saved)
    except OSError:
        common.log("holmes pause file was not saved; the write is denied")
        return _deny(pause, "the paused turn could not be stored")
    return {"state": "posted", "post_id": post_id}


def on_card_reaction(post_id: str, bot_id: str, get: Callable[[str], Any],
                     reply: Callable[..., Any]) -> str:
    """Re-read the card and its reactions, then resume HolmesGPT at most once."""
    pause = llm.load_pause(post_id)
    if not pause or not pause.get("calls"):
        return "ignored"
    if pause.get("state") != "pending":
        return "decided"
    if not bot_id:
        return "pending"
    try:
        post = get(f"/posts/{post_id}") or {}
        reactions = get(f"/posts/{post_id}/reactions") or []
    except (OSError, TimeoutError, ValueError) as exc:
        common.log(f"holmes pause re-read failed: {getattr(exc, 'code', type(exc).__name__)}")
        return "unavailable"
    if not isinstance(post, dict) or not isinstance(reactions, list):
        return "unavailable"
    verdict = writes.card_verdict(post, reactions, pause, cfg.APPROVER_IDS, bot_id)
    if verdict == "pending":
        return "pending"
    claimed = llm.claim_pause(post_id)
    if not claimed:
        return "decided"
    stop = cfg.killed()                            # checked again at the moment of the decision
    decisions = writes.decisions(claimed, verdict == "approved", stop)
    channel = str(post.get("channel_id") or claimed.get("channel_id") or "")
    try:
        answer = _resume(claimed, decisions)
    except (OSError, TimeoutError, ValueError) as exc:
        llm.finish_pause(post_id, "failed", type(exc).__name__)
        reply(channel, post_id, ":x: The decision was recorded and HolmesGPT did not resume. Nothing further will run.", "notice")
        return "failed"
    ran = any(item.get("approved") for item in decisions)
    llm.finish_pause(post_id, "done", "approved" if ran else ("killed" if stop and verdict == "approved" else verdict))
    if ran:
        text = f":white_check_mark: Approved. HolmesGPT ran the write.\n\n{answer}"
    elif verdict == "approved":
        text = f":x: The check mark was re-read, and the kill switch is present ({stop}). Nothing ran."
    elif verdict == "invalid":
        text = ":x: The card no longer matches what HolmesGPT asked to run. Nothing ran."
    else:
        text = f":x: Denied. Nothing ran.\n\n{answer}"
    reply(channel, post_id, common.chat_safe(text, 2000), "notice")
    return "approved" if ran else "denied"
