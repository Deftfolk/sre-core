"""HolmesGPT over /api/chat: one investigation, and the resume of a write it paused."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .. import prompting as pr

from . import common
from . import config as cfg


def llm_calls(data: dict[str, Any], history: list[dict[str, str]] | None) -> int:
    """LLM turns in this run. HolmesGPT 0.50's /api/chat does not return num_llm_calls (the server
    copies only the result's metadata); every turn appends one assistant message to the history."""
    def assistants(msgs: Any) -> int:
        return sum(1 for m in (msgs or []) if isinstance(m, dict) and m.get("role") == "assistant")
    return max(assistants(data.get("conversation_history")) - assistants(history), 0)


# HolmesGPT 0.50 StructuredToolResultStatus: success | error | no_data | approval_required |
# frontend_pause. A call that ran and answered (even "no data") is evidence; an error is not.
TOOL_OK = {"success", "no_data"}


def tool_counts(data: dict[str, Any]) -> tuple[int, int]:
    """(tool calls, tool calls that succeeded) from /api/chat's tool_calls (ToolCallResult.result.status)."""
    calls = [c for c in data.get("tool_calls") or [] if isinstance(c, dict)]
    ok = sum(1 for c in calls if str((c.get("result") or {}).get("status") or "") in TOOL_OK)
    return len(calls), ok


def holmes_model(config: Path | None = None) -> str:
    """The model sent with every run: HOLMES_MODEL, else config.yaml's `model:` (the eval winner).
    Empty when neither is readable: the run is then refused (never the server's silent default)."""
    if cfg.HOLMES_MODEL:
        return cfg.HOLMES_MODEL
    try:
        text = (config or cfg.HOLMES_CONFIG).read_text()
    except OSError:
        return ""
    m = re.search(r"^model:\s*['\"]?([A-Za-z0-9_./:-]+)", text, re.M)
    return m.group(1) if m else ""


def holmes_healthy(timeout: float = 5) -> bool:
    """HolmesGPT 0.50's liveness route: GET /healthz answers 200 {"status": "healthy"} once the
    server listens (server.py; no API key needed). Any error = not up yet."""
    try:
        with urllib.request.urlopen(f"{cfg.HOLMES_URL}/healthz", timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


class ReadyGate:
    """The startup race (the bridge can start before HolmesGPT listens): before the FIRST run, poll
    /healthz for up to HOLMES_READY_WAIT seconds, calling `meanwhile` (the critical relay) between
    polls, so a page is never held behind the wait. Once healthy it stays open for the process's
    life (a later outage is an ordinary failed run, retried). Not healthy in time: False, and the
    caller leaves its runs for the next tick without spending an attempt."""

    def __init__(self, probe=holmes_healthy, sleep=time.sleep, clock=time.monotonic, interval: float = 5) -> None:
        self.probe, self.sleep, self.clock, self.interval = probe, sleep, clock, interval
        self.ready = False

    def __call__(self, meanwhile=None) -> bool:
        if self.ready:
            return True
        deadline = self.clock() + cfg.HOLMES_READY_WAIT
        while True:
            if self.probe():
                self.ready = True
                return True
            if self.clock() >= deadline:
                common.log(f"HolmesGPT not healthy after {cfg.HOLMES_READY_WAIT}s; runs wait for the next tick")
                return False
            if meanwhile:
                meanwhile()
            self.sleep(self.interval)


def run_holmes(prompt: str, max_steps: int = 25, history: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """One investigate-only HolmesGPT run on the pod's server; returns {result, steps, seconds, model,
    tools, tools_ok, ok, raw | error}. The model is always explicit and recorded. ok = at least one
    tool call succeeded (grounded). max_steps is the server's (config max_steps); kept for the call
    signature. history: earlier turns as conversation_history (first message system; HolmesGPT
    replaces it with its own)."""
    started = time.monotonic()
    model = holmes_model()

    def failed(why: str) -> dict[str, Any]:
        return {"result": f"_HolmesGPT failed ({why}); see the bridge log._", "steps": 0,
                "seconds": round(time.monotonic() - started), "model": model or "unset",
                "ok": False, "tools": 0, "tools_ok": 0, "error": True}

    if not model:
        common.log("HolmesGPT run refused: no model (HOLMES_MODEL unset and config.yaml has no model:)")
        return failed("no model configured")
    body: dict[str, Any] = {"ask": prompt, "model": model}
    if history:
        body["conversation_history"] = history
    req = urllib.request.Request(
        f"{cfg.HOLMES_URL}/api/chat", method="POST",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": cfg.holmes_api_key()})
    try:
        with urllib.request.urlopen(req, timeout=cfg.HOLMES_TIMEOUT) as resp:
            data = json.loads(resp.read() or b"{}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return failed(str(getattr(exc, "code", None) or type(exc).__name__))
    if not isinstance(data, dict):
        return failed("malformed response")
    tools, ok = tool_counts(data)
    return {"result": pr.clean_answer(data.get("analysis") or "") or "_(no answer)_",
            "steps": llm_calls(data, history), "seconds": round(time.monotonic() - started),
            "model": model, "ok": ok > 0, "tools": tools, "tools_ok": ok, "raw": data}


def run_holmes_streaming(prompt: str, alert: dict[str, Any]) -> dict[str, Any]:
    """An alert investigation with HolmesGPT's upstream tool approval on (streamed). Same result shape as run_holmes,
    plus `pause` when HolmesGPT stopped before a write, and `raw` with every tool call for the record."""
    from . import writes
    started = time.monotonic()
    model = holmes_model()
    if not model:
        return {"result": "_HolmesGPT failed (no model configured); see the bridge log._", "steps": 0, "seconds": 0,
                "model": "unset", "ok": False, "tools": 0, "tools_ok": 0, "error": True}

    def send(body: dict[str, Any]):
        req = urllib.request.Request(f"{cfg.HOLMES_URL}/api/chat", method="POST", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Accept": "text/event-stream",
                                              "X-API-Key": cfg.holmes_api_key()})
        with urllib.request.urlopen(req, timeout=cfg.HOLMES_TIMEOUT) as resp:
            yield from writes.sse_events(resp)

    out = writes.investigate(prompt, alert, model, send, killed=cfg.killed(), clean=pr.clean_answer,
                            max_rounds=cfg.WRITE_ROUNDS)
    error = out["outcome"] == "error"
    return {"result": out["answer"], "steps": 0, "seconds": round(time.monotonic() - started), "model": model,
            "ok": out["tools_ok"] > 0, "tools": out["tools"], "tools_ok": out["tools_ok"], "pause": out.get("pause"),
            "raw": {"analysis": out["answer"], "tool_calls": [
                {"tool_name": c["tool_name"], "params": c["params"],
                 "result": {"status": c["status"], "data": c["data"]}} for c in out["tool_calls"]]},
            **({"error": True} if error else {})}


def resume(history: list, model: str, decisions: list[dict[str, Any]]) -> str:
    """Continue a paused /api/chat turn. `decisions` is HolmesGPT's tool_decisions.

    enable_tool_approval must travel with the decisions: the server drops them when the request leaves it false.
    """
    body = {"ask": "", "model": model, "stream": True, "enable_tool_approval": True,
            "conversation_history": history, "tool_decisions": decisions}
    req = urllib.request.Request(f"{cfg.HOLMES_URL}/api/chat", method="POST", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Accept": "text/event-stream",
                                          "X-API-Key": cfg.holmes_api_key()})
    answer = ""
    with urllib.request.urlopen(req, timeout=cfg.HOLMES_TIMEOUT) as resp:
        from . import writes
        for event, data in writes.sse_events(resp):
            if event == "ai_answer_end":
                answer = str(data.get("analysis") or "")
            elif event == "error":
                raise ValueError(str(data.get("msg") or data.get("description") or "stream error")[:200])
    return answer or "_(no answer)_"


def pause_path(post_id: str) -> Path:
    if not cfg.MM_ID.match(post_id):
        raise ValueError("pause post id")
    return cfg.DATA_DIR / "holmes-pauses" / f"{post_id}.json"


def save_pause(post_id: str, pause: dict[str, Any]) -> None:
    common.write_private(pause_path(post_id), json.dumps(pause, sort_keys=True))


def load_pause(post_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(pause_path(post_id).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def claim_pause(post_id: str) -> dict[str, Any] | None:
    """Mark a pending pause started, once. A second caller gets None, including one that raced the first."""
    data = load_pause(post_id)
    if not data or data.get("state") != "pending":
        return None
    token = os.urandom(8).hex()
    data["state"] = "started"
    data["claim"] = token
    save_pause(post_id, data)
    again = load_pause(post_id)
    if not again or again.get("claim") != token:
        return None
    return again


def finish_pause(post_id: str, state: str, detail: str) -> None:
    data = load_pause(post_id) or {"state": state}
    data["state"] = state
    data["detail"] = str(detail)[:500]
    save_pause(post_id, data)

