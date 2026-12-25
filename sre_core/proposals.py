"""Proposals from HolmesGPT (docs/PLAN.md B4): pause-mode frontend tools generated from the product's catalog.

The model can propose, never run: one `propose_<action>` tool per catalog action with at least one target an
alert may trigger (targets in an enum). Each call is checked here (the target fits the firing alert per the
catalog, one proposal per investigation, grounded in at least one successful tool result, no kill switch) and
then QUEUED; the bridge holds no signing key. The actuator takes the queue, checks every guard again, signs the
proposal and posts the card itself (actuator-only signing). The model is told what happened in plain words.

HolmesGPT 0.50 streams /api/chat as server-sent events and pauses on a frontend tool call
(`approval_required` with `pending_frontend_tool_calls`); the bridge answers with `frontend_tool_results`.
Standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .guards import Catalog

TOOL_PREFIX = "propose_"
MAX_ROUNDS = 5
MAX_QUEUED = 20
TOOL_OK = {"success", "ok", "SUCCESS"}
_TEXT_DROP = re.compile(r"[^A-Za-z0-9 .,:;()'/+&?!_=#%<>\-–—]")


class ProposalError(ValueError):
    pass


def clean_text(v: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", _TEXT_DROP.sub(" ", str(v or ""))).strip()[:limit]


def frontend_tools(cat: Catalog) -> list[dict[str, Any]]:
    """One pause-mode tool per action with at least one alert-triggerable target."""
    tools = []
    for name, a in sorted(cat.actions.items()):
        targets = sorted(t for t, s in a["targets"].items() if t != "*" and s.get("alerts"))
        if not targets:
            continue
        summary = str(a.get("summary") or name.replace("_", " "))
        tools.append({
            "name": TOOL_PREFIX + name,
            "mode": "pause",
            "description": (f"PROPOSE (never run) this remediation for an approver: {summary}. Call it at most once, "
                            "only after your tools returned data that shows this action fixes the firing alert you are "
                            "investigating, and only for a target in the enum. Proposing changes nothing: the actuator "
                            "re-checks it, an approver decides in chat, and you are told what happened. Do not propose "
                            "when the cause is data, disk, a key, configuration, a policy or a memory limit."),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": targets, "description": "what to act on"},
                    "reason": {"type": "string", "maxLength": 500, "description": "one sentence: why this fixes the alert"},
                    "evidence": {"type": "string", "maxLength": 1000,
                                 "description": "the tool results that show it (tool names and what they returned)"},
                },
                "required": ["target", "reason", "evidence"],
                "additionalProperties": False,
            },
        })
    return tools


def tool_request(cat: Catalog, tool_name: Any, args: Any) -> dict[str, str]:
    """A propose_* call checked against the same rules as its schema."""
    name = str(tool_name or "")
    if not name.startswith(TOOL_PREFIX) or name[len(TOOL_PREFIX):] not in cat.actions:
        raise ProposalError(f"{name} is not a proposal tool")
    action = name[len(TOOL_PREFIX):]
    if not isinstance(args, dict) or set(args) - {"target", "reason", "evidence"} or "target" not in args:
        raise ProposalError("expected exactly target, reason and evidence")
    target = str(args["target"])
    if target == "*" or not cat.target(action, target) or target not in cat.actions[action]["targets"]:
        raise ProposalError(f"{target} is not a target of {action}")
    if not cat.target(action, target).get("alerts"):
        raise ProposalError(f"{action} on {target} can only be proposed by an owner")
    reason = clean_text(args.get("reason"), 500)
    if not reason:
        raise ProposalError("a reason is required")
    return {"action": action, "target": target, "reason": reason, "evidence": clean_text(args.get("evidence"), 1000)}


def decide(cat: Catalog, alert: dict[str, Any], tool_name: str, args: Any, tools_ok: int, made: list[dict],
           queue: Callable[[dict], None], stops: Iterable[tuple[Path, str]] = (), now: dt.datetime | None = None) -> str:
    """What the model is told after a propose_* call. Queued only when every check passes."""
    try:
        req = tool_request(cat, tool_name, args)
    except ProposalError as exc:
        return f"REFUSED: {exc}. Nothing was proposed and nothing ran. Do not call it again; finish your answer."
    labels = alert.get("labels") or {}
    why = next((w for path, w in stops if Path(path).exists()), "")
    why = why or ("one proposal per investigation" if made else
                  "no tool returned data before the proposal (not grounded)" if tools_ok < 1 else
                  f"the alert {labels.get('alertname')} does not justify {req['action']} on {req['target']}"
                  if not cat.alert_allows(req["action"], req["target"], labels) else "")
    if why:
        made.append({**req, "status": "refused", "why": why})
        return f"REFUSED: {why}. Nothing was proposed and nothing ran. Do not call it again; finish your answer."
    at = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queue({**req, "alertname": str(labels.get("alertname") or ""), "fingerprint": str(alert.get("fingerprint") or ""),
           "tools_ok": tools_ok, "at": at})
    made.append({**req, "status": "queued"})
    return ("QUEUED for an approver's decision: the actuator re-checks it and posts a signed card. Nothing has run and "
            "nothing runs without that approval. Finish your answer; say you proposed it, never that it was done.")


def sse_events(lines: Iterable[Any]) -> Iterator[tuple[str, dict]]:
    """(event, data) pairs from a text/event-stream body."""
    event, data = "", []
    for raw in lines:
        line = (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw).rstrip("\r\n")
        if not line:
            if event:
                try:
                    payload = json.loads("\n".join(data) or "{}")
                except ValueError:
                    payload = {}
                yield event, payload if isinstance(payload, dict) else {}
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    if event:
        try:
            payload = json.loads("\n".join(data) or "{}")
        except ValueError:
            payload = {}
        yield event, payload if isinstance(payload, dict) else {}


def investigate(prompt: str, alert: dict[str, Any], cat: Catalog, model: str,
                send: Callable[[dict], Iterator[tuple[str, dict]]], queue: Callable[[dict], None],
                stops: Iterable[tuple[Path, str]] = (), clean: Callable[[str], str] = str) -> dict[str, Any]:
    """One investigation with the catalog's propose_* tools. Result: outcome ok|ungrounded|error, answer, tools,
    tools_ok, tool_names, seconds, proposals."""
    tools = frontend_tools(cat)
    started = time.monotonic()
    body: dict[str, Any] = {"ask": prompt, "model": model, "stream": True, "frontend_tools": tools}
    names: list[str] = []
    ok, made, answer = 0, [], None
    try:
        for _ in range(MAX_ROUNDS + 1):
            paused = None
            for event, data in send(body):
                if event == "tool_calling_result":
                    tname = str(data.get("tool_name") or data.get("name") or "")
                    if tname.startswith(TOOL_PREFIX):
                        continue
                    names.append(tname)
                    ok += str((data.get("result") or {}).get("status") or "") in TOOL_OK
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
            calls = [c for c in paused.get("pending_frontend_tool_calls") or [] if isinstance(c, dict)]
            if paused.get("pending_approvals") or not calls:
                raise ValueError("HolmesGPT paused for something other than a proposal")
            results = [{"tool_call_id": str(c.get("tool_call_id") or ""), "tool_name": str(c.get("tool_name") or ""),
                        "result": decide(cat, alert, str(c.get("tool_name") or ""), c.get("arguments") or {}, ok, made,
                                         queue, stops)} for c in calls]
            body = {"ask": "", "model": model, "stream": True, "frontend_tools": tools,
                    "conversation_history": paused.get("conversation_history") or [], "frontend_tool_results": results}
    except (OSError, TimeoutError, ValueError) as exc:
        return {"outcome": "error", "answer": f"_HolmesGPT failed ({getattr(exc, 'code', None) or type(exc).__name__})._",
                "tools": len(names), "tools_ok": ok, "tool_names": sorted(set(names)),
                "seconds": round(time.monotonic() - started), "proposals": made}
    return {"outcome": "ok" if ok else "ungrounded", "answer": clean(answer or "") or "_(no answer)_",
            "tools": len(names), "tools_ok": ok, "tool_names": sorted(set(names)),
            "seconds": round(time.monotonic() - started), "proposals": made}


# ── the queue between the bridge and the actuator (files in the bridge's state dir) ─────────────────────────

def queue_to(directory: Path) -> Callable[[dict], None]:
    def queue(req: dict) -> None:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in sorted(directory.glob("*.json"))[:-(MAX_QUEUED - 1) or None]:
            old.unlink(missing_ok=True)                   # the oldest go first: a stale proposal is worth least
        name = f"{time.time_ns():020d}-{os.urandom(4).hex()}.json"
        fd = os.open(directory / f".{name}", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(req, fh, sort_keys=True)
        os.replace(directory / f".{name}", directory / name)
    return queue


QUEUE_ID = re.compile(r"^\d{20}-[0-9a-f]{8}$")


def take(directory: Path) -> list[dict]:
    """Every queued request, each with its `queue_id`. A request is marked taken (renamed `.taken`), not removed:
    it goes only when the actuator acks it after recording it (ack()), so a crash in between loses nothing; a taken
    request that was never acked is returned again, oldest first."""
    out = []
    if not directory.is_dir():
        return out
    for p in sorted(directory.glob("*.json.taken")) + sorted(directory.glob("*.json")):
        qid = p.name.split(".json", 1)[0]
        if not QUEUE_ID.match(qid):
            continue
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            p.unlink(missing_ok=True)                 # unreadable: nothing to replay
            continue
        if p.suffix == ".json":
            os.replace(p, directory / f"{qid}.json.taken")
        if isinstance(data, dict):
            out.append({**data, "queue_id": qid})
    return out


def ack(directory: Path, ids: list[str]) -> int:
    """Remove the taken requests the actuator has recorded (a card posted, or a refusal audited)."""
    n = 0
    for qid in ids:
        if QUEUE_ID.match(str(qid)):
            f = directory / f"{qid}.json.taken"
            if f.exists():
                f.unlink()
                n += 1
    return n
