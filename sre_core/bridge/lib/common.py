"""Shared plumbing with no bridge state: the log line, ET/UTC time helpers, the HTTP seams
(http_json, post_json), private atomic writes, and the text neutralisers for GitHub and Mattermost."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import config as cfg

ET = ZoneInfo(cfg.TIMEZONE)          # the product's clock (pack schedule.timezone); the name stays for its callers


def log(msg: str) -> None:
    print(f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} {msg}", flush=True)


def alert_state(alert: dict[str, Any]) -> str:
    return str((alert.get("status") or {}).get("state") or "active")


MENTION = re.compile(r"(?<![A-Za-z0-9._%+-])@(?=[A-Za-z0-9])")


def no_mentions(text: str) -> str:
    """Text for GitHub: no @mentions (a zero-width space after @; e-mail addresses untouched). The
    agent's answers or alert text can never notify a GitHub user."""
    return MENTION.sub("@\u200b", str(text or ""))


def neutralise(text: str) -> str:
    """Untrusted text in a fenced block: no fence breaks, @-mentions, HTML comments or markers."""
    text = re.sub(r"<!--.*?-->", "", str(text), flags=re.S)
    text = text.replace("```", "ʼʼʼ").replace("<!--", "‹!--")
    return re.sub(r"@(?=[A-Za-z0-9-])", "@​", text)


def write_private(path: Path, text: str) -> None:
    """Atomic, durable write, owner-only from the first byte (0600; a missing directory 0700).

    The same semantics as the host jobs' atomic write: a uniquely named temp file in
    the target's directory (mkstemp: 0600, never shared by concurrent writers), written, flushed and
    fsynced, renamed over the target, then the directory fsynced so the rename survives a crash. On
    failure the temp file is removed and the target is untouched."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def today_et(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(ET)).astimezone(ET).date().isoformat()


def iso_utc(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def parse_time(ts: Any) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def write_json(path: Path, data: Any) -> None:
    write_private(path, json.dumps(data, indent=1, sort_keys=True))


def http_json(method: str, url: str, token: str | None = None, body: Any = None,
              auth_scheme: str = "Bearer") -> Any:
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Accept", "application/vnd.github+json" if "api.github.com" in url else "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"{auth_scheme} {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


MM_MAX_POST = 15_000                   # Mattermost splits posts above 16383 characters


def chat_safe(text: str, limit: int = MM_MAX_POST) -> str:
    """Model or alert text for Mattermost: no channel-wide or user mentions (only the bridge's own
    critical prefix may notify), bounded length."""
    text = re.sub(r"@(?=[A-Za-z0-9_.-])", "@\u200b", str(text or ""))
    text = re.sub(r"<!(channel|here|all|everyone)>", r"<! \1>", text)
    return text if len(text) <= limit else text[: limit - 40] + "\n\n_(truncated; see the issue)_"


def post_json(url: str, body: dict[str, Any], token: str | None = None) -> int:
    """POST JSON, return the HTTP status (bodies are ignored: Mattermost hooks answer `ok`)."""
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status
