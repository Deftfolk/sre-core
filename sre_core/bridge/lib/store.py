"""State on the data volume: state.json (plus the history/ mirror HolmesGPT may read), private
0600 records of every run, pruning, and loud handling of a state file that cannot be parsed."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

from . import common, telemetry
from . import config as cfg


def record(kind: str, key: str, prompt: str, run: dict[str, Any], now: dt.datetime | None = None,
           data_dir: Path | None = None) -> Path | None:
    """Keep every run (prompt, answer, tool calls with truncated results) on the data volume, 0600:
    incident/health → investigations/<YYYY-MM-DD>/<HHMMSS>-<kind>-<key>.json (HolmesGPT's history
    toolset and the evals read these); chat → conversations/… (never mounted into HolmesGPT: one
    person's questions are not another's tool output)."""
    root = data_dir or cfg.DATA_DIR
    base = root / ("conversations" if kind == "chat" else "investigations")
    when = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    raw = run.get("raw") or {}
    calls = [{"tool": c.get("tool_name"), "params": (c.get("result") or {}).get("params") or c.get("params"),
              "status": (c.get("result") or {}).get("status"),
              "result": str((c.get("result") or {}).get("data") or (c.get("result") or {}).get("error") or "")[:4000]}
             for c in raw.get("tool_calls") or [] if isinstance(c, dict)]
    rec = {"kind": kind, "key": key, "at": when.isoformat(timespec="seconds"), "model": run.get("model"),
           "seconds": run.get("seconds"), "steps": run.get("steps"), "ok": run.get("ok"),
           "tools": run.get("tools"), "tools_ok": run.get("tools_ok"),
           "prompt": prompt, "answer": raw.get("analysis") or run.get("result"), "tool_calls": calls}
    try:
        path = base / when.date().isoformat() / f"{when:%H%M%S}-{kind}-{re.sub(r'[^A-Za-z0-9_.-]', '_', key)[:60]}.json"
        common.write_private(path, json.dumps(rec, indent=1, default=str))
        cutoff = (when.date() - dt.timedelta(days=cfg.RECORD_KEEP_DAYS)).isoformat()
        for old in base.iterdir():
            if old.is_dir() and old.name < cutoff:
                for f in old.iterdir():
                    f.unlink()
                old.rmdir()
        return path
    except OSError as exc:
        common.log(f"could not record the run: {exc}")
        return None


class CorruptState(Exception):
    """A state file exists but cannot be parsed (it has been moved aside)."""


def read_json(path: Path, metrics: telemetry.Metrics | None = None) -> dict[str, Any]:
    """{} when missing. A file that cannot be parsed (or is not an object) is moved aside to
    <name>.corrupt-<UTC>, logged and counted, and CorruptState is raised: the caller decides whether
    to start fresh (incident and chat state) or fail closed (actions)."""
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeDecodeError):
        pass
    aside = path.with_name(f"{path.name}.corrupt-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%S%f}")
    with contextlib.suppress(OSError):
        os.replace(path, aside)
    (metrics or telemetry.METRICS).state_corrupt += 1
    common.log(f"STATE CORRUPT: {path.name} could not be parsed; moved aside to {aside.name}")
    raise CorruptState(path.name)


def load_state(path: Path) -> dict[str, Any]:
    try:
        st = read_json(path)
    except CorruptState:
        st = {}
    st.setdefault("alerts", {})
    st.setdefault("investigations", {})
    return st


HISTORY_FIELDS = ("issue", "status", "last_day", "alertname", "opened_at", "resolved_at")


def mirror_history(path: Path, state: dict[str, Any]) -> None:
    """history/state.json = the incident `alerts` map only, and only HISTORY_FIELDS of each record
    (the bridge's bookkeeping stays private). HolmesGPT's incident/history toolset mounts history/
    and investigations/ read-only; it never sees the data volume's root (actions.json proposals,
    chatops.json, the heartbeat)."""
    alerts = {fp: {k: r[k] for k in HISTORY_FIELDS if k in r}
              for fp, r in (state.get("alerts") or {}).items() if isinstance(r, dict)}
    common.write_json(path.parent / cfg.HISTORY_DIR / cfg.STATE_FILE, {"alerts": alerts})


def save_state(path: Path, state: dict[str, Any]) -> None:
    common.write_json(path, state)
    if path.name == cfg.STATE_FILE:
        mirror_history(path, state)


def prune_state(state: dict[str, Any], now: dt.datetime) -> None:
    """Bounded state: resolved alerts older than ALERT_KEEP_DAYS, past days' counters and slots."""
    cutoff = now - dt.timedelta(days=cfg.ALERT_KEEP_DAYS)
    state["alerts"] = {fp: r for fp, r in state["alerts"].items()
                       if r.get("status") != "resolved" or (common.parse_time(r.get("resolved_at")) or now) >= cutoff}
    day = common.today_et(now)
    state["investigations"] = {d: n for d, n in state["investigations"].items() if d >= day}
    if isinstance(state.get("health"), dict):
        state["health"] = {d: v for d, v in state["health"].items() if d >= day}


def record_rel(path: Path | None) -> str:
    try:
        return str(path.relative_to(cfg.DATA_DIR)) if path else ""
    except ValueError:
        return ""
