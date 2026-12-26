"""The contract's guards (CONTRACT.md section 3) and the product action catalog (docs/PLAN.md A2).

Every guard is a pure function over the actuator's audit records, its state and Alertmanager's firing alerts, so
any product's actuator applies the same rules:

- rate limits: at most `max_per_day` executions across the stack per 24 h, one per action and target per
  `per_target_hours`;
- loop breaker: the same alert firing again within `loop_minutes` of an execution on that target trips a breaker
  that only the owner resets;
- confirmation: a non-human trigger must be an alert firing in Alertmanager (by fingerprint, under that name, for
  at least `confirm_minutes`, with the labels the catalog requires for that target); model text never passes;
- postcondition: the triggering alert must resolve within `postcondition_minutes` of an execution, else it is
  reported (never retried);
- levels: every action is APPROVE until the contract's guards for a higher level exist (CEILING_LEVELS).

Standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

LEVELS = ("OBSERVE", "AUTO-READ", "AUTO-NOTIFY", "APPROVE", "NEVER-AUTO")      # the contract's vocabulary
CEILING_LEVELS = frozenset({"APPROVE"})                                        # what a catalog may use today
ALERT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
FP_RE = re.compile(r"^[0-9a-f]{8,32}$")
_LABEL = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_ACTION = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_TARGET = re.compile(r"^(?:\*|[a-z0-9][a-z0-9_.-]{0,62})$")


@dataclass(frozen=True)
class Limits:
    max_per_day: int = 3
    per_target_hours: int = 6
    loop_minutes: int = 60
    confirm_minutes: int = 5
    postcondition_minutes: int = 10


def _ts(s: Any) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        try:
            return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(dt.timezone.utc)
        except ValueError:
            return None


def _stamp(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _after(rec: dict[str, Any], t: dt.datetime) -> bool:
    at = _ts(rec.get("at"))
    return at is not None and at >= t


def _target(rec: dict[str, Any]) -> str:
    """A record's target: Deftfolk-style `target`, else the single param value of a core record."""
    if rec.get("target"):
        return str(rec["target"])
    params = rec.get("params") or {}
    return str(next(iter(params.values()))) if isinstance(params, dict) and len(params) == 1 else ""


def executions(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Actions that really ran (or started to): a dry run changes nothing, so it counts toward neither the rate
    limits nor the loop breaker. An unknown mode counts (fail closed)."""
    return [r for r in records if r.get("event") == "started" and r.get("mode") != "dry-run"]


def rate_limited(records: list[dict[str, Any]], action: str, target: str, now: dt.datetime,
                 limits: Limits = Limits()) -> str:
    """Why this execution would exceed a rate limit, or ""."""
    runs = executions(records)
    day = [r for r in runs if _after(r, now - dt.timedelta(days=1))]
    if len(day) >= limits.max_per_day:
        return f"rate limit: {len(day)} actions ran in the last 24 h (limit {limits.max_per_day})"
    window = now - dt.timedelta(hours=limits.per_target_hours)
    if any(r.get("action") == action and _target(r) == target and _after(r, window) for r in runs):
        return f"rate limit: {action} on {target} already ran in the last {limits.per_target_hours} h"
    return ""


def breaker(state: dict[str, Any], action: str, target: str) -> str:
    b = (state.get("breakers") or {}).get(f"{action}/{target}")
    return f"loop breaker tripped at {b.get('at')} ({b.get('why')}); only the owner resets it" if b else ""


def loop_check(state: dict[str, Any], records: list[dict[str, Any]], action: str, target: str, alertname: str,
               now: dt.datetime, limits: Limits = Limits()) -> str:
    """The same alert again within the loop window of an execution of this action on this target: trip the
    breaker (recorded in state["breakers"]) and say why; else ""."""
    window = now - dt.timedelta(minutes=limits.loop_minutes)
    for r in executions(records):
        trig = r.get("trigger") or {}
        if r.get("action") == action and _target(r) == target and _after(r, window) \
                and trig.get("kind") == "alert" and trig.get("alertname") == alertname:
            why = f"{alertname} fired again within {limits.loop_minutes} min of {r.get('id')}"
            state.setdefault("breakers", {})[f"{action}/{target}"] = {"at": _stamp(now), "why": why}
            return why
    return ""


def reset_breaker(state: dict[str, Any], action: str, target: str) -> bool:
    return (state.get("breakers") or {}).pop(f"{action}/{target}", None) is not None


def alertmanager_firing(http: Callable[..., Any], url: str, auth_header: dict[str, str] | None = None) -> list[dict]:
    """Active, not silenced, not inhibited alerts from Alertmanager v2. Raises RuntimeError when it cannot be read
    (a guard that cannot confirm must wait, never pass)."""
    try:
        data = http("GET", f"{url.rstrip('/')}/api/v2/alerts?active=true&silenced=false&inhibited=false",
                    headers=auth_header or {})
    except Exception as exc:  # noqa: BLE001 — any failure means "cannot confirm"
        raise RuntimeError(f"Alertmanager: {type(exc).__name__}") from None
    if not isinstance(data, list):
        raise RuntimeError("Alertmanager: unexpected response")
    return [a for a in data if isinstance(a, dict) and (a.get("status") or {}).get("state", "active") == "active"]


def confirm(catalog: "Catalog", firing: list[dict[str, Any]], action: str, target: str, trigger: dict[str, Any],
            now: dt.datetime, limits: Limits = Limits()) -> str:
    """"" when the trigger is an alert firing in Alertmanager by its fingerprint, under its name, long enough, with
    the labels the catalog requires for this target; else why not."""
    name, fp = str(trigger.get("alertname") or ""), str(trigger.get("fingerprint") or "")
    if not (ALERT_RE.match(name) and FP_RE.match(fp)):
        return "a non-human trigger needs an alert name and fingerprint"
    match = [a for a in firing if a.get("fingerprint") == fp]
    if not match:
        return f"no firing alert {name} ({fp}) in Alertmanager"
    labels = match[0].get("labels") or {}
    if labels.get("alertname") != name:
        return f"Alertmanager names that alert {labels.get('alertname')!r}, not {name!r}"
    since = _ts(match[0].get("startsAt"))
    if since is None:
        return "the alert has no readable start time"
    if now - since < dt.timedelta(minutes=limits.confirm_minutes):
        return f"{name} has fired for less than {limits.confirm_minutes} minutes"
    if not catalog.alert_allows(action, target, labels):
        return f"the catalog does not allow {name} to trigger {action} on {target}"
    return ""


def postconditions(watch: dict[str, Any], firing: list[dict[str, Any]], now: dt.datetime,
                   limits: Limits = Limits()) -> list[tuple[str, bool, dict[str, Any]]]:
    """For every watched execution older than the postcondition window: (proposal id, resolved?, watch entry).
    The entries returned are removed from `watch`; younger ones stay."""
    out = []
    fps = {a.get("fingerprint") for a in firing}
    for pid, w in list(watch.items()):
        at = _ts(w.get("at"))
        if at is None:
            watch.pop(pid)
            continue
        if now - at < dt.timedelta(minutes=limits.postcondition_minutes):
            continue
        watch.pop(pid)
        fp = ((w.get("proposal") or {}).get("trigger") or {}).get("fingerprint")
        out.append((pid, fp not in fps, w))
    return out


# ── the product's catalog file ───────────────────────────────────────────────────────────────────────────────

class CatalogError(ValueError):
    """The catalog file is invalid; str() lists every problem."""


@dataclass(frozen=True)
class Catalog:
    """A product's actions: {action: {kind, targets: {target|*: {level, alerts: {alertname: {label: value}}}}}}.
    `kind` names a core executor or a product plugin; the core checks it is one it knows."""
    actions: dict[str, dict[str, Any]]

    def target(self, action: str, target: str) -> dict[str, Any]:
        targets = (self.actions.get(action) or {}).get("targets") or {}
        return targets.get(target) or targets.get("*") or {}

    def level(self, action: str, target: str) -> str:
        return str(self.target(action, target).get("level") or "")

    def alert_allows(self, action: str, target: str, labels: dict[str, Any]) -> bool:
        need = (self.target(action, target).get("alerts") or {}).get(str((labels or {}).get("alertname") or ""))
        return need is not None and all(str((labels or {}).get(k, "")) == str(v) for k, v in need.items())


def load_catalog(path: str | Path, kinds: set[str] | frozenset[str] | None) -> Catalog:
    """The validated catalog (every problem listed at once). `kinds`: executor kinds the actuator can run (None:
    not checked here — the bridge only posts cards; the actuator refuses an unknown kind)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogError(f"{path}: unreadable ({exc.__class__.__name__})") from None
    return parse_catalog(data, kinds, str(path))


def parse_catalog(data: Any, kinds: set[str] | frozenset[str] | None, path: str = "catalog") -> Catalog:
    """load_catalog's checks on already-parsed data (an eval case carries its own catalog)."""
    p: list[str] = []
    acts = data.get("actions") if isinstance(data, dict) else None
    if not isinstance(acts, dict) or not acts:
        raise CatalogError(f"{path}: needs a non-empty actions object")
    for name, a in acts.items():
        where = f"actions.{name}"
        if not _ACTION.match(str(name)):
            p.append(f"{where}: action names are lowercase identifiers")
        if not isinstance(a, dict):
            p.append(f"{where}: an object")
            continue
        extra = set(a) - {"kind", "targets", "summary", "undo", "emoji", "gates", "mcp"}
        if extra:
            p.append(f"{where}: unknown {', '.join(sorted(extra))}")
        if "mcp" in a:
            mcp = a.get("mcp")
            tools = mcp.get("tools") if isinstance(mcp, dict) else None
            match = mcp.get("match") if isinstance(mcp, dict) else None
            tool_ok = isinstance(tools, list) and tools and all(
                isinstance(t, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,60}", t) for t in tools)
            if not isinstance(mcp, dict) or set(mcp) - {"tools", "match"} or not tool_ok or not (
                    isinstance(match, str) and _TARGET.match(match)):
                p.append(f"{where}.mcp: {{tools: [tool names], match: target}}")
        if kinds is not None and a.get("kind") not in kinds:
            p.append(f"{where}.kind: {a.get('kind')!r} is not an executor this actuator has ({', '.join(sorted(kinds))})")
        if not (isinstance(a.get("gates", []), list) and all(isinstance(g, str) and _ACTION.match(g) for g in a.get("gates", []))):
            p.append(f"{where}.gates: a list of gate names")
        if "emoji" in a and not (isinstance(a["emoji"], str) and re.fullmatch(r"[a-z0-9_+-]{1,40}", a["emoji"])):
            p.append(f"{where}.emoji: a chat emoji name")
        targets = a.get("targets")
        if not isinstance(targets, dict) or not targets:
            p.append(f"{where}.targets: a non-empty object")
            continue
        for t, spec in targets.items():
            tw = f"{where}.targets.{t}"
            if not _TARGET.match(str(t)):
                p.append(f"{tw}: a target name or *")
            if not isinstance(spec, dict):
                p.append(f"{tw}: an object")
                continue
            extra = set(spec) - {"level", "alerts", "candidate", "note", "container", "namespace"}
            if extra:
                p.append(f"{tw}: unknown {', '.join(sorted(extra))}")
            if "container" in spec and not (isinstance(spec["container"], str) and _TARGET.match(spec["container"])):
                p.append(f"{tw}.container: the container, pod or job label this target maps to")
            if "namespace" in spec and not (isinstance(spec["namespace"], str) and _TARGET.match(spec["namespace"])):
                p.append(f"{tw}.namespace: the namespace this target is rolled out in")
            if spec.get("level") not in LEVELS:
                p.append(f"{tw}.level: one of {', '.join(LEVELS)}")
            elif spec["level"] not in CEILING_LEVELS:
                p.append(f"{tw}.level: {spec['level']} is above the core's ceiling ({', '.join(sorted(CEILING_LEVELS))}) "
                         "until the contract's guards for it exist")
            alerts = spec.get("alerts", {})
            if not isinstance(alerts, dict) or not all(
                    ALERT_RE.match(str(n)) and isinstance(lb, dict)
                    and all(_LABEL.match(str(k)) and isinstance(v, str) for k, v in lb.items())
                    for n, lb in alerts.items()):
                p.append(f"{tw}.alerts: {{AlertName: {{label: value}}}}")
    if p:
        raise CatalogError(f"{path}: invalid catalog: " + "; ".join(p))
    return Catalog(acts)
