"""Read-only view of the product's OpenShell sandboxes for the observer.

Uses the product's pinned OpenShell CLI wrapper (pack integrations.openshell.cli: its gateway, its config).
Only read verbs are ever run (sandbox list / sandbox get / logs). Every output is redacted with the
same rules as the podman view; names are validated against `sandbox list`.

  sandboxes                    name, phase, restarts, last termination, conditions
  logs <name> [tail] [since]   the sandbox's supervisor and gateway log lines (N <= 300, since <= 24h)
  denials <name> [since]       only the policy decisions that DENIED something (OCSF lines)
  metrics                      Prometheus lines: <prefix>_sandbox_ready / _restarts_total / _denials
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from . import config
from . import podman as podman_ro

def cli() -> Path | None:
    """The product's pinned OpenShell CLI wrapper (pack integrations.openshell.cli), or None without OpenShell."""
    return config.OPENSHELL_CLI
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


def _run(args: list[str], timeout: float = 60) -> str:
    CLI = cli()
    if CLI is None or not CLI.exists():
        raise podman_ro.UsageError("OpenShell is not installed on this host (no CLI wrapper)")
    proc = subprocess.run([str(CLI), *args], capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise podman_ro.UsageError(f"openshell exited {proc.returncode}: {podman_ro.redact(proc.stderr.strip())[:300]}")
    return proc.stdout


def _list() -> list[dict]:
    """Every sandbox on the product's gateway, in every workspace (the product's own and the SRE agent's `sre`)."""
    return json.loads(_run(["sandbox", "list", "--all-workspaces", "-o", "json"]) or "{}").get("sandboxes") or []


def _ws(s: dict) -> str:
    return str(s.get("workspace") or "default")


def _find(name: str) -> tuple[str, str]:
    """(workspace, name) for `name` or `workspace/name`; ambiguous plain names must be qualified."""
    ws, _, nm = name.rpartition("/")
    if not NAME_RE.match(nm) or (ws and not NAME_RE.match(ws)):
        raise podman_ro.UsageError(f"unknown sandbox {name!r} (see /v1/sandboxes)")
    hits = [s for s in _list() if s.get("name") == nm and (not ws or _ws(s) == ws)]
    if len(hits) != 1:
        raise podman_ro.UsageError(f"{'ambiguous' if hits else 'unknown'} sandbox {name!r}: use workspace/name "
                                   "(see /v1/sandboxes)")
    return _ws(hits[0]), nm


def _get(name: str, workspace: str = "default") -> dict:
    text = _run(["sandbox", "get", name, "--workspace", workspace])
    restarts = re.search(r"Restart count:\s+(\d+)", text)
    last = re.search(r"LastTermination: \S+ \((\w+)\) - (.*)", text)
    return {"name": name, "workspace": workspace,
            "phase": (re.search(r"Phase:\s+(\S+)", text) or [None, "unknown"])[1],
            "restarts": int(restarts.group(1)) if restarts else 0,
            "last_termination": f"{last.group(1)}: {last.group(2).strip()}" if last else "",
            "conditions": [c.strip() for c in re.findall(r"^\s+- ([A-Z]\w+: (?:True|False)\b.*)$", text, re.M)][:8]}


def cmd_sandboxes() -> str:
    return podman_ro.redact(json.dumps([_get(s["name"], _ws(s)) for s in _list()], indent=1))


def _since(since: str | None) -> str:
    since = since or "30m"
    m = podman_ro.SINCE_RE.match(since)
    if not m or int(m.group(1)) * podman_ro._UNIT[m.group(2)] > podman_ro.MAX_SINCE_SECONDS:
        raise podman_ro.UsageError("since must look like 30m / 6h and be <= 24h")
    return since


def cmd_logs(name: str, tail: str = "100", since: str | None = None) -> str:
    if not tail.isdigit() or not 1 <= int(tail) <= podman_ro.MAX_TAIL:
        raise podman_ro.UsageError(f"tail must be 1..{podman_ro.MAX_TAIL}")
    ws, nm = _find(name)
    lines = _run(["logs", nm, "--since", _since(since), "--workspace", ws], timeout=90).splitlines()
    return podman_ro.redact("\n".join(lines[-int(tail):]) + "\n")


def _denials(name: str, since: str, workspace: str = "default") -> list[str]:
    out = _run(["logs", name, "--since", since, "--source", "sandbox", "--workspace", workspace], timeout=90)
    return [ln for ln in out.splitlines() if " DENIED " in ln]


def cmd_denials(name: str, since: str | None = None) -> str:
    ws, nm = _find(name)
    lines = _denials(nm, _since(since), ws)
    return podman_ro.redact("\n".join(lines[-podman_ro.MAX_TAIL:]) + "\n") if lines else "no denials\n"


def metrics() -> list[str]:
    """Prometheus lines; empty when OpenShell is not installed (the scrape stays healthy)."""
    CLI = cli()
    if CLI is None or not CLI.exists():
        return []
    out, up = [], 1
    try:
        for s in _list():
            g = _get(s["name"], _ws(s))
            lab = f'sandbox="{g["name"]}",workspace="{g["workspace"]}"'
            out.append(f"__P__sandbox_ready{{{lab}}} {1 if g['phase'] == 'Ready' else 0}")
            out.append(f"__P__sandbox_restarts_total{{{lab}}} {g['restarts']}")
            out.append(f"__P__sandbox_denials_15m{{{lab}}} {len(_denials(g['name'], '15m', g['workspace']))}")
    except Exception:  # noqa: BLE001 — reported as __P__observer_openshell_up 0
        up = 0
    return [*out, f"__P__observer_openshell_up {up}"]
