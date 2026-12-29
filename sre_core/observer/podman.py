#!/usr/bin/env python3
"""Read-only podman access for the SRE agent, served by server.py on the host.

Allowlisted verbs only, never a shell:
  ps                         running + stopped containers (json, trimmed)
  inspect <container>        state / restarts / health / mounts; every env VALUE redacted
  logs <container> [tail] [since]   last N lines (N <= 300), since <= 24h; secrets redacted
  stats                      one-shot resource usage

The container must look like a podman name and exist in `podman ps -a`. Output is redacted
for token / key / password shapes (plus the pack's observer.redact patterns) before the agent sees it.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

import os  # noqa: E402
# in the agent's pod the observer uses the client-only `podman-remote` against the socket it is given (CONTAINER_HOST)
PODMAN = os.environ.get("SRE_PODMAN", "podman")

from . import config  # noqa: E402

# The pack's observer.pods.
def stack_pods() -> frozenset[str]:
    """The product's pods (pack observer.pods): other projects' containers on the same machine stay invisible."""
    return config.PODS
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
SINCE_RE = re.compile(r"^([1-9][0-9]{0,3})(s|m|h)$")
MAX_TAIL = 300
MAX_SINCE_SECONDS = 24 * 3600
_UNIT = {"s": 1, "m": 60, "h": 3600}

# A secret-bearing key: password / token / secret / *_KEY / credential / account number, with any
# prefix (GITHUB_TOKEN, APCA_API_SECRET_KEY, access_token, DB_PASSWORD). `\b` alone misses them:
# `_` is a word character, so `GITHUB_TOKEN` has no boundary before TOKEN. `tokens_used` and
# `max_tokens` are not keys we redact (no suffix after the keyword other than _key/_id/_number).
_SECRET_KEY = (
    r"[A-Za-z0-9_.-]*?"
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credentials?"
    r"|[A-Za-z0-9]+[_-]key|account(?:[_-]?(?:number|num|no|id))?|acct)"
    r"(?:[_-]?(?:key|id|number))?"
)
# The value after `=` / `:` — a JSON string (also escaped inside another JSON string), a quoted
# string, or a bare word (any escaping depth: logs of logs). Objects/arrays (`"token": {`) are left for the inner keys to match.
_SECRET_VALUE = r"""(?:\\+"(?:(?!\\+")[^\n])*\\+"|"(?:[^"\\]|\\.)*"|'[^']*'|[^\s,;&"'{}\[\]]+)"""

_REDACTIONS = [
    (re.compile(r"-----BEGIN [A-Z ]*(PRIVATE )?KEY-----.*?-----END [A-Z ]*KEY-----", re.S), "[REDACTED KEY]"),
    (re.compile(r"(?i)\b(bearer|token|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}"), "[REDACTED]"),
    # key=value, key: value, "key": "value", 'key': 'value', \"key\": \"value\"
    (re.compile(r"(?i)(?<![A-Za-z0-9])(" + _SECRET_KEY + r")(\\*[\"']?\s*[=:]\s*)" + _SECRET_VALUE),
     r"\1\2[REDACTED]"),
    (re.compile(r"(?i)(postgres(?:ql)?://[^:/\s]+:)[^@\s]+@"), r"\1[REDACTED]@"),
    # Product-specific identifiers (account numbers, ...) come from the pack: observer.redact.
]


class UsageError(Exception):
    pass


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    for pattern, repl in config.EXTRA_REDACTIONS:
        text = pattern.sub(repl, text)
    return text


def _podman_env() -> dict[str, str]:
    """The process environment: in the agent's pod CONTAINER_HOST names the socket podman-remote talks to."""
    return dict(os.environ)


def _run(argv: list[str]) -> str:
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=_podman_env())
    if proc.returncode != 0:
        raise UsageError(f"podman exited {proc.returncode}: {redact(proc.stderr.strip())[:500]}")
    return proc.stdout


def _stack_rows() -> list[dict]:
    rows = json.loads(_run([PODMAN, "ps", "-a", "--format", "json"]) or "[]")
    return [r for r in rows if r.get("PodName") in stack_pods() and not str(_name(r)).endswith("-infra")]


def _name(row: dict) -> str:
    names = row.get("Names") or []
    return names[0] if isinstance(names, list) and names else str(names)


def known_containers() -> set[str]:
    return {_name(r) for r in _stack_rows()}


def _container(name: str) -> str:
    if not NAME_RE.match(name or ""):
        raise UsageError("invalid container name")
    if name not in known_containers():
        raise UsageError(f"unknown container {name!r} (see `ps`)")
    return name


def cmd_ps() -> str:
    keep = ("PodName", "State", "Status", "Image", "StartedAt", "Exited", "ExitCode", "Restarts")
    out = [{"Name": _name(r), **{k: r.get(k) for k in keep if k in r}} for r in _stack_rows()]
    return json.dumps(out, indent=1, default=str)


def _redact_inspect(obj):
    for item in obj if isinstance(obj, list) else [obj]:
        cfg = item.get("Config") or {}
        if isinstance(cfg.get("Env"), list):
            cfg["Env"] = [e.split("=", 1)[0] + "=[REDACTED]" for e in cfg["Env"]]
        for m in item.get("Mounts") or []:
            if "secret" in str(m.get("Source", "")).lower() or "secret" in str(m.get("Destination", "")).lower():
                m["Source"] = "[REDACTED secret mount]"
        item.pop("HostConfig", None)          # carries env files, secret bind paths
        (item.get("Config") or {}).pop("Annotations", None)
    return obj


def cmd_inspect(name: str) -> str:
    data = json.loads(_run([PODMAN, "inspect", _container(name)]) or "[]")
    return redact(json.dumps(_redact_inspect(data), indent=1, default=str))


def cmd_logs(name: str, tail: str = "100", since: str | None = None) -> str:
    if not tail.isdigit() or not 1 <= int(tail) <= MAX_TAIL:
        raise UsageError(f"tail must be 1..{MAX_TAIL}")
    argv = [PODMAN, "logs", "--tail", tail]
    if since:
        m = SINCE_RE.match(since)
        if not m or int(m.group(1)) * _UNIT[m.group(2)] > MAX_SINCE_SECONDS:
            raise UsageError("since must look like 30m / 6h and be <= 24h")
        argv += ["--since", since]
    argv.append(_container(name))
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=_podman_env())
    if proc.returncode != 0:
        raise UsageError(f"podman exited {proc.returncode}")
    return redact((proc.stdout or "") + (proc.stderr or ""))   # podman logs mixes streams


def cmd_stats() -> str:
    """One-shot usage of this stack's containers only (other projects stay invisible)."""
    rows = json.loads(_run([PODMAN, "stats", "--no-stream", "--format", "json"]) or "[]")
    mine = known_containers()
    return json.dumps([r for r in rows if isinstance(r, dict) and r.get("name", r.get("Name")) in mine], indent=1)


def main(argv: list[str]) -> int:
    verbs = {"ps": (cmd_ps, 0, 0), "inspect": (cmd_inspect, 1, 1), "logs": (cmd_logs, 1, 3), "stats": (cmd_stats, 0, 0)}
    if not argv or argv[0] not in verbs:
        print(f"usage: sre-observer-podman {{{'|'.join(verbs)}}} ...", file=sys.stderr)
        return 2
    fn, lo, hi = verbs[argv[0]]
    args = [a for a in argv[1:] if a != ""]
    if not lo <= len(args) <= hi:
        print(f"{argv[0]}: expected {lo}..{hi} arguments", file=sys.stderr)
        return 2
    try:
        sys.stdout.write(fn(*args))
    except UsageError as exc:
        print(f"sre-observer-podman: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
