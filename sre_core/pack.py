"""The SRE core's product pack loader (README.md): a product's facts — namespaces, GitHub and
Mattermost names, alert routing, schedules, paging, observer scope — read from one JSON file instead of
being hard-coded in the core.

Standard library only (a chat bridge in a container and host jobs both import it). A pack
that does not validate is refused as a whole with every problem listed: the core never runs on a partial or
guessed product definition. The result is read-only.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA = "sre-pack/v1"
ENV = "SRE_PACK_FILE"

_ID = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
_LABEL_PREFIX = re.compile(r"^[a-z0-9]+(?:\.[a-z0-9-]+)+\.$")
_REPO = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")          # Mattermost channel/team, pod, label value
_PROP = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_STATE_ROOT = re.compile(r"^~/[A-Za-z0-9._-]+$")

TOP = {"_doc", "schema", "id", "namespace", "github", "mattermost", "routing", "schedule", "paging", "observer",
       "integrations"}
_LOOPBACK_URL = re.compile(r"^https?://(?:127\.0\.0\.1|localhost):[0-9]{1,5}$")


class PackError(ValueError):
    """The pack is invalid; str() lists every problem."""


def _freeze(v: Any) -> Any:
    if isinstance(v, dict):
        return MappingProxyType({k: _freeze(x) for k, x in v.items()})
    if isinstance(v, list):
        return tuple(_freeze(x) for x in v)
    return v


def _names(problems: list[str], where: str, value: Any, min_len: int = 1) -> None:
    if not isinstance(value, list) or len(value) < min_len or not all(isinstance(x, str) and _NAME.match(x) for x in value):
        problems.append(f"{where}: a list of at least {min_len} names ([a-z0-9][a-z0-9_.-]*)")
    elif len(set(value)) != len(value):
        problems.append(f"{where}: duplicates")


def _keys(problems: list[str], where: str, value: Any, required: set[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        problems.append(f"{where}: an object")
        return {}
    missing, extra = required - set(value), set(value) - required - optional
    if missing:
        problems.append(f"{where}: missing {', '.join(sorted(missing))}")
    if extra:
        problems.append(f"{where}: unknown {', '.join(sorted(extra))}")
    return value


def validate(data: Any) -> list[str]:
    """Every problem with a pack document; [] = valid."""
    p: list[str] = []
    d = _keys(p, "pack", data, TOP - {"_doc"}, frozenset({"_doc"}))
    if d.get("schema") != SCHEMA:
        p.append(f"schema: must be {SCHEMA}")
    if not isinstance(d.get("id"), str) or not _ID.match(d["id"]):
        p.append("id: lowercase letters, digits and dashes")

    ns = _keys(p, "namespace", d.get("namespace"), {"label_prefix", "state_root"})
    if ns and not (isinstance(ns.get("label_prefix"), str) and _LABEL_PREFIX.match(ns["label_prefix"])):
        p.append("namespace.label_prefix: a reverse-DNS prefix ending in a dot (com.example.)")
    if ns and not (isinstance(ns.get("state_root"), str) and _STATE_ROOT.match(ns["state_root"])):
        p.append("namespace.state_root: ~/<one directory>")

    gh = _keys(p, "github", d.get("github"), {"incident_repo", "incident_app"})
    if gh and not (isinstance(gh.get("incident_repo"), str) and _REPO.match(gh["incident_repo"])):
        p.append("github.incident_repo: owner/name")
    if gh and not (isinstance(gh.get("incident_app"), str) and _NAME.match(gh["incident_app"])):
        p.append("github.incident_app: an App slug")

    mm = _keys(p, "mattermost", d.get("mattermost"), {"team", "channels"})
    if mm and not (isinstance(mm.get("team"), str) and _NAME.match(mm["team"])):
        p.append("mattermost.team: a team name")
    ch = _keys(p, "mattermost.channels", mm.get("channels"), {"critical", "decisions", "engineering", "conversations"}) if mm else {}
    for k in ("critical", "decisions", "engineering"):
        if ch and not (isinstance(ch.get(k), str) and _NAME.match(ch[k])):
            p.append(f"mattermost.channels.{k}: a channel name")
    if ch:
        _names(p, "mattermost.channels.conversations", ch.get("conversations"), 0)

    rt = _keys(p, "routing", d.get("routing"), {"severities", "delegated_teams", "never_investigate",
                                                "default_owner", "default_team"})
    if rt:
        if not isinstance(rt.get("severities"), list) or not rt["severities"] or \
                not set(rt["severities"]) <= {"critical", "warning", "info"}:
            p.append("routing.severities: a non-empty subset of critical, warning, info")
        _names(p, "routing.delegated_teams", rt.get("delegated_teams"), 0)
        if not isinstance(rt.get("never_investigate"), list) or \
                not all(isinstance(x, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,80}", x) for x in rt["never_investigate"]):
            p.append("routing.never_investigate: alert names")
        for k in ("default_owner", "default_team"):
            if not (isinstance(rt.get(k), str) and _NAME.match(rt[k])):
                p.append(f"routing.{k}: a name")

    sc = _keys(p, "schedule", d.get("schedule"), {"timezone", "health_slots"})
    if sc:
        try:
            ZoneInfo(str(sc.get("timezone")))
        except (ZoneInfoNotFoundError, ValueError):
            p.append("schedule.timezone: an IANA time zone")
        slots = sc.get("health_slots")
        if not isinstance(slots, dict) or not all(
                isinstance(k, str) and _NAME.match(k) and isinstance(v, list) and len(v) == 2
                and all(isinstance(x, int) and not isinstance(x, bool) for x in v) and 0 <= v[0] <= 23 and 0 <= v[1] <= 59
                for k, v in slots.items()):
            p.append("schedule.health_slots: {name: [hour 0-23, minute 0-59]}")

    pg = _keys(p, "paging", d.get("paging"), {"ack_prop"})
    if pg and not (isinstance(pg.get("ack_prop"), str) and _PROP.match(pg["ack_prop"])):
        p.append("paging.ack_prop: a Mattermost post prop name")

    ob = _keys(p, "observer", d.get("observer"), {"pods"})
    if ob:
        _names(p, "observer.pods", ob.get("pods"))

    it = _keys(p, "integrations", d.get("integrations"), {"prometheus"})
    if it and not (isinstance(it.get("prometheus"), str) and _LOOPBACK_URL.match(it["prometheus"])):
        p.append("integrations.prometheus: the host's loopback URL (http://127.0.0.1:<port>)")
    return p


def load(path: str | os.PathLike | None = None) -> MappingProxyType:
    """The validated, read-only pack from `path`, else $SRE_PACK_FILE. Raises PackError (all problems listed)."""
    raw = path or os.environ.get(ENV) or ""
    if not str(raw).strip():
        raise PackError(f"no pack file: pass a path or set {ENV}")
    where = Path(raw)
    try:
        data = json.loads(where.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PackError(f"{where}: unreadable ({e.__class__.__name__})") from None
    problems = validate(data)
    if problems:
        raise PackError(f"{where}: invalid pack: " + "; ".join(problems))
    return _freeze(data)
