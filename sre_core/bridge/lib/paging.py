"""Mattermost through the incoming webhook: chat_post, chatops.json, and the critical relay (every
severity="critical" alert paged once with @channel and once more when it is gone)."""

from __future__ import annotations

import re
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import common, store
from . import config as cfg

# Pages: every alert labelled severity="critical" (any team) — the rule's severity is the contract,
# not a list here that drifts from the rules (audit #8).
CRITICAL_SEVERITY = "critical"

URGENT = {"priority": "urgent"}                         # free post-priority label (no ack: that needs a licence)

# Step 11d: acknowledging a page = a ✅ reaction by an owner/operator on the critical post (the free
# equivalent of the licensed "request acknowledgement"). Recorded in chatops.json with the account.
ACK_PROP = cfg.PAGING_ACK_PROP       # pack paging.ack_prop

ACK_EMOJI = frozenset({"white_check_mark", "heavy_check_mark", "ballot_box_with_check"})

chat_lock = threading.Lock()          # guards chatops.json


_channel_ids: dict[str, str] = {}


def _channel_id(name: str) -> str:
    """A channel's ID by name in the pack's team (the bridge bot's API), cached for the process."""
    if name not in _channel_ids:
        team = cfg.TEAM
        req = urllib.request.Request(f"{cfg.MM_URL}/api/v4/teams/name/{team}/channels/name/{name}",
                                     headers={"Authorization": f"Bearer {cfg.MM_BOT_TOKEN}"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            _channel_ids[name] = str(json.loads(resp.read() or b"{}").get("id") or "")
    return _channel_ids[name]


def journey_channel(severity: str) -> str:
    """Where an investigation is shown: the critical channel for a critical alert, else mattermost.channels.non_critical
    (default: the critical channel too)."""
    return cfg.CRITICAL_CHANNEL if str(severity).lower() == "critical" else cfg.NON_CRITICAL_CHANNEL


def journey_post(text: str, *, root_id: str = "", props: dict[str, str] | None = None,
                 post: Callable[..., Any] | None = None, channel: str = "") -> str:
    """One bot post in the incident channel, in `root_id`'s thread when that id is set.

    Returns the new post's id, or "" when chat is not configured or the post did not land. This is the
    visible investigation (a progress line, then the findings under it). It is not an approval card:
    a paused write gets its own top-level card in the decisions channel, and only a reaction on that card approves."""
    channel = channel or cfg.CRITICAL_CHANNEL
    if not (cfg.MM_BOT_TOKEN and cfg.MM_URL and channel):
        return ""
    try:
        body: dict[str, Any] = {"channel_id": _channel_id(channel), "message": text,
                                "props": props or {}}
        if root_id:
            body["root_id"] = root_id
        result = (post or _post_returning)(f"{cfg.MM_URL}/api/v4/posts", body, cfg.MM_BOT_TOKEN)
    except urllib.error.HTTPError as exc:
        common.log(f"mattermost journey post: HTTP {exc.code}")
        return ""
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
        common.log(f"mattermost journey post failed: {type(exc).__name__}")
        return ""
    if isinstance(result, dict):
        return str(result.get("id") or "")
    return ""


def _post_returning(url: str, body: dict[str, Any], token: str | None = None) -> Any:
    return common.http_json("POST", url, token, body)


def bot_post(text: str, channel: str, post: Callable[..., int] | None = None, props: dict[str, str] | None = None,
             priority: dict[str, str] | None = None) -> bool:
    """One message in `channel` as the bridge's bot. The incoming webhook is locked to the critical channel (chat
    setup), so every other channel is posted through the API. Never raises."""
    try:
        body: dict[str, Any] = {"channel_id": _channel_id(channel), "message": text, "props": props or {}}
        if priority:
            body["metadata"] = {"priority": priority}
        (post or common.post_json)(f"{cfg.MM_URL}/api/v4/posts", body, cfg.MM_BOT_TOKEN)
        return True
    except urllib.error.HTTPError as exc:
        common.log(f"mattermost bot post to {channel}: HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
        common.log(f"mattermost bot post to {channel} failed: {type(exc).__name__}")
    return False


def chat_post(text: str, channel: str | None = None, post: Callable[..., int] | None = None,
              props: dict[str, str] | None = None, priority: dict[str, str] | None = None,
              silent: bool = True) -> bool:
    """One message through the incoming webhook. Never raises: chat is a mirror, the issue is the
    record. Logs only the status (the webhook URL is a secret).

    Quiet by default, enforced by the server: `silent` is Mattermost 12.2's IncomingWebhookRequest
    field (`"silent": true`, server/public/model/incoming_webhook.go), stored as the post prop
    `silent_notification`, so the post is in the channel but notifies nobody (no desktop, push or
    mention notification, whatever the reader's settings). Only what needs a human now passes
    silent=False: critical pages, decisions, answers to a person's own question."""
    if channel and channel != cfg.CRITICAL_CHANNEL and cfg.MM_BOT_TOKEN and cfg.MM_URL:
        return bot_post(text, channel, post, props, priority)     # the locked webhook would refuse another channel
    if not cfg.MM_WEBHOOK:
        return False
    body: dict[str, Any] = {"text": text}
    if silent:
        body["silent"] = True

    if props:
        body["props"] = props
    if priority:
        body["priority"] = priority
    try:
        (post or common.post_json)(cfg.MM_WEBHOOK, body)
        return True
    except urllib.error.HTTPError as exc:
        common.log(f"mattermost webhook: HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        common.log(f"mattermost webhook unreachable: {type(exc).__name__}")
    return False


def bridge_props(kind: str, run: dict[str, Any]) -> dict[str, str]:
    """Marks the bridge's incident / health posts so a conversation under one starts from that
    investigation (its record on the data volume; path relative to OPS_DATA_DIR)."""
    props = {f"{cfg.PROP_PREFIX}_holmes": kind}
    if run.get("record_path"):
        props[f"{cfg.PROP_PREFIX}_record"] = str(run["record_path"])
    return props


def load_chat(path: Path) -> dict[str, Any]:
    """chatops.json. Unparseable: moved aside, logged, counted, and started fresh (a fresh `paged`
    map re-pages what is still firing: a duplicate page beats a missed one)."""
    try:
        st = store.read_json(path)
    except store.CorruptState:
        st = {}
    st.setdefault("paged", {})
    st.setdefault("asked", {})          # ET day → chat questions (count against CHAT_DAILY_CAP)
    st.setdefault("ask_times", [])      # epoch seconds of recent questions (hourly limit)
    return st


def chat_used(path: Path, day: str) -> int:
    with chat_lock:
        return int(load_chat(path)["asked"].get(day, 0))


def page_text(a: dict[str, Any]) -> str:
    labels = a.get("labels") or {}
    name = re.sub(r"[^A-Za-z0-9_.:-]", "", str(labels.get("alertname", "alert")))[:80]
    return (f"@channel :rotating_light: **CRITICAL {name}** "
            f"(severity {common.chat_safe(labels.get('severity', '?'), 20)}, team {common.chat_safe(labels.get('team', 'none'), 20)}) "
            f"firing since {common.chat_safe(str(a.get('startsAt', '?'))[:19], 25)}Z")


def critical_alerts(alerts: list[dict[str, Any]], chat_path: Path, post=None) -> list[tuple[str, str]]:
    """@channel once per firing severity="critical" alert (any team), a plain note once it is gone.
    Text: alertname, severity, team, start — never annotations, values or logs. A silenced or
    inhibited alert is not paged (a silence is a decision) and is not "resolved" either. The state
    lock is never held across a Mattermost call; each page is recorded right after it is sent."""
    present: dict[str, dict[str, Any]] = {}
    for a in alerts:
        labels = a.get("labels") or {}
        if labels.get("severity") == CRITICAL_SEVERITY and labels.get("alertname") not in cfg.NEVER and a.get("fingerprint"):
            present[str(a["fingerprint"])] = a
    with chat_lock:
        paged = dict(load_chat(chat_path)["paged"])
    to_page = [(fp, a) for fp, a in sorted(present.items()) if fp not in paged and common.alert_state(a) == "active"]
    gone = [(fp, rec) for fp, rec in sorted(paged.items()) if fp not in present]
    out: list[tuple[str, str]] = []
    for fp, a in to_page:
        name = str((a.get("labels") or {}).get("alertname"))
        if chat_post(page_text(a), channel=cfg.CRITICAL_CHANNEL, post=post, priority=URGENT, silent=False,
                     props={ACK_PROP: "critical", "fingerprint": fp}):
            with chat_lock:
                st = load_chat(chat_path)
                st["paged"][fp] = {"alertname": name, "since": a.get("startsAt")}
                store.save_state(chat_path, st)
            out.append(("critical", name))
    for fp, rec in gone:
        name = re.sub(r"[^A-Za-z0-9_.:-]", "", str(rec.get("alertname")))[:80]
        # resolved: good news, nobody needs waking for it (silent; still visible in the channel)
        if chat_post(f":white_check_mark: resolved: **{name}**", channel=cfg.CRITICAL_CHANNEL, post=post):
            with chat_lock:
                st = load_chat(chat_path)
                st["paged"].pop(fp, None)
                st.setdefault("acks", {}).pop(fp, None)
                st["acks"] = {k: v for k, v in st["acks"].items() if k in st["paged"]}     # no orphans
                store.save_state(chat_path, st)
            out.append(("resolved", name))
    return out
