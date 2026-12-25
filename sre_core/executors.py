"""Executors and plugins (docs/PLAN.md A3).

An executor runs one approved action and returns (status, detail): status is executed | failed | refused |
dry-run. The registry maps a catalog `kind` to an executor; products add their own kinds and gates through a
plugin file inside their pack directory (`register(registry)`), loaded explicitly, never discovered.

Built-in kinds:
- `ansible_playbook`: the product's playbook for the action (pack paths.playbooks/<action>.yml), always with
  --check first; dry-run mode stops after a passing check;
- `restart_workload`: a Podman pod, or a sandboxed agent's OpenShell sandbox, under the deploy lock;
- `container_exec_json`: one argv inside a container (no shell), the last JSON line of its output is the result;
- `rollback_pins`: re-pin digests in a pins file (key: image@sha256:...), only when the current value is `from`.

Standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

MAX_DETAIL = 2500
Executor = Callable[..., tuple[str, str]]          # (ctx: Context, proposal) -> (status, detail)
Gate = Callable[..., tuple[bool, str]]             # (ctx: Context, proposal) -> (open?, why)


@dataclass
class Context:
    """What an executor or gate may use: the IO seam, the pack, the catalog entry and the mode."""
    io: Any
    pack: Any
    catalog: Any
    pack_dir: Path
    state_dir: Path
    mode: str = "dry-run"                       # execute | dry-run
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Registry:
    executors: dict[str, Executor] = field(default_factory=dict)
    gates: dict[str, Gate] = field(default_factory=dict)
    collectors: dict[str, Callable[[], Any]] = field(default_factory=dict)   # observer: read-only /v1/<name>
    card_lines: dict[str, Callable[[dict], str]] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)                      # observer: product gauges
    settings: dict[str, Any] = field(default_factory=dict)                     # executor settings (product facts)

    def setting(self, name: str, value: Any) -> None:
        """A product fact an executor needs (e.g. `restart_workload`'s deploy lock), given by the pack's plugin."""
        if name in self.settings:
            raise ValueError(f"setting {name} is already registered")
        self.settings[name] = value

    def collector(self, name: str, fn: Callable[[], Any]) -> None:
        """A read-only view of the product's own state, served by the observer at /v1/<name> (redacted)."""
        import re as _re
        if not _re.fullmatch(r"[a-z][a-z0-9-]{1,30}", name) or name in self.collectors:
            raise ValueError(f"collector name {name!r} is invalid or already registered")
        self.collectors[name] = fn

    def card_line(self, action: str, fn: Callable[[dict], str]) -> None:
        self.card_lines[action] = fn

    def metric(self, name: str, fn: Callable[[], float], help_: str) -> None:
        """A product value the observer exports as <metric_prefix>_<name> (a gauge) on /metrics."""
        import re as _re
        if not _re.fullmatch(r"[a-z][a-z0-9_]{1,60}", name) or name in self.metrics:
            raise ValueError(f"metric name {name!r} is invalid or already registered")
        self.metrics[name] = (fn, help_)

    def executor(self, kind: str, fn: Executor) -> None:
        if kind in self.executors:
            raise ValueError(f"executor kind {kind!r} is already registered")
        self.executors[kind] = fn

    def gate(self, name: str, fn: Gate) -> None:
        if name in self.gates:
            raise ValueError(f"gate {name!r} is already registered")
        self.gates[name] = fn


def _tail(text: str, lines: int = 25) -> str:
    return "\n".join((text or "").strip().splitlines()[-lines:])[-MAX_DETAIL:]


def _run(io, argv: list[str], timeout: float, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    try:
        return io.run(argv, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"TIMEOUT after {int(timeout)} s")


def target_of(p: dict[str, Any]) -> str:
    params = p.get("params") or {}
    return str(params.get("target", next(iter(params.values()), ""))) if isinstance(params, dict) and params else ""


# ── built-ins ───────────────────────────────────────────────────────────────────────────────────────────────

CORE_PLAYBOOKS = Path(__file__).resolve().parent.parent / "ansible_collections" / "deftfolk" / "sre_core" / "playbooks" / "actions"


def ansible_playbook(ctx: Context, p: dict[str, Any]) -> tuple[str, str]:
    """The pack's playbook for the action, else the core's generic one (restart_container, restart_pod,
    restart_host_job). A catalog target may name its real container/pod/label (`container`)."""
    play = ctx.pack_dir / ctx.pack["paths"]["playbooks"] / f"{p['action']}.yml"
    if not play.is_file():
        play = CORE_PLAYBOOKS / f"{p['action']}.yml"
    if not play.is_file():
        return "refused", f"no playbook for {p['action']} in the pack or the core"
    target = target_of(p)
    spec = ctx.catalog.target(p["action"], target) if ctx.catalog is not None else {}
    extra = json.dumps({"action_id": p["id"], "action_target": target, "action_container": spec.get("container") or target,
                        "action_params": p.get("params") or {}})
    argv = ["ansible-playbook", str(play), "--extra-vars", extra]
    inventory = ctx.extra.get("inventory")
    if inventory:
        argv[1:1] = ["-i", str(inventory)]
    chk = _run(ctx.io, [*argv, "--check"], 1800, ctx.extra.get("env"))
    if chk.returncode != 0:
        return "failed", f"--check failed (exit {chk.returncode}); nothing was changed\n{_tail(chk.stdout + chk.stderr)}"
    if ctx.mode != "execute":
        return "dry-run", f"DRY-RUN: --check passed\n{_tail(chk.stdout)}"
    run = _run(ctx.io, argv, 3600, ctx.extra.get("env"))
    return ("executed" if run.returncode == 0 else "failed"), f"{play.name} exit {run.returncode}\n{_tail(run.stdout + run.stderr)}"


RESTART_WORKLOAD_SETTINGS = ("lock_program", "lock")     # the product's deploy lock: its program and lock file


def restart_workload(ctx: Context, p: dict[str, Any]) -> tuple[str, str]:
    from . import actuator                          # the engine's lock-held restart
    if ctx.mode != "execute":
        return "dry-run", f"DRY-RUN: would restart {target_of(p)}"
    x = ctx.extra
    missing = [k for k in RESTART_WORKLOAD_SETTINGS if not x.get(k)]
    if missing:                                     # from_files refuses such a catalog; never a KeyError mid-action
        return "refused", f"restart_workload is not configured: {', '.join(missing)} (the pack's plugin sets them)"
    sandboxed = frozenset(x.get("sandboxed") or ())
    if target_of(p) in sandboxed and not x.get("openshell_cli"):
        return "refused", "a sandboxed target needs integrations.openshell.cli in the pack"
    return actuator.restart_workload(ctx.io, Path(x["lock_program"]), Path(x["lock"]), target_of(p), p["id"],
                                     x.get("poll", 3.0), sandboxed, x.get("openshell_cli"))


def container_exec_json(container: str, argv: list[str], ok_codes: dict[int, str] | None = None) -> Executor:
    """An executor that runs `argv` in `container` (podman exec, no shell) and reports its last JSON line."""
    codes = ok_codes or {0: "executed"}

    def run(ctx: Context, p: dict[str, Any]) -> tuple[str, str]:
        if ctx.mode != "execute":
            return "dry-run", f"DRY-RUN: would run {argv[0]} in {container}"
        proc = _run(ctx.io, ["podman", "exec", container, *argv], 300)
        data = None
        for line in reversed((proc.stdout or "").strip().splitlines()):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
        detail = json.dumps(data, sort_keys=True) if isinstance(data, dict) else _tail(proc.stdout + proc.stderr)
        return codes.get(proc.returncode, "failed"), detail[:MAX_DETAIL]
    return run


_PIN = re.compile(r"^(?P<key>[a-z0-9_]+):\s*(?P<ref>\S+)\s*$")


def repin(text: str, changes: dict[str, dict[str, str]]) -> str:
    """`changes` {key: {from, to}} applied to `key: ref` lines; refuses when a key's current ref is not `from`."""
    out, seen = [], set()
    for line in text.splitlines(keepends=True):
        m = _PIN.match(line.rstrip("\n"))
        if m and m.group("key") in changes:
            want = changes[m.group("key")]
            if m.group("ref") != want["from"]:
                raise ValueError(f"{m.group('key')}: pinned {m.group('ref')}, not {want['from']}")
            line = f"{m.group('key')}: {want['to']}\n"
            seen.add(m.group("key"))
        out.append(line)
    missing = set(changes) - seen
    if missing:
        raise ValueError(f"not pinned in the file: {', '.join(sorted(missing))}")
    return "".join(out)


# ── plugins ─────────────────────────────────────────────────────────────────────────────────────────────────

class PluginError(RuntimeError):
    pass


def load_plugins(pack_dir: Path, rel: str, registry: Registry) -> None:
    """Load the product's plugin file (inside its pack directory only) and call its register(registry)."""
    base = pack_dir.resolve()
    path = (pack_dir / rel).resolve()
    if base not in path.parents or not path.is_file() or path.suffix != ".py":
        raise PluginError(f"plugins must be a .py file inside the pack directory: {rel}")
    spec = importlib.util.spec_from_file_location(f"sre_pack_plugins_{abs(hash(str(path)))}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    reg = getattr(mod, "register", None)
    if not callable(reg):
        raise PluginError(f"{rel}: defines no register(registry)")
    reg(registry)


def builtin_registry() -> Registry:
    r = Registry()
    r.executor("ansible_playbook", ansible_playbook)
    r.executor("restart_workload", restart_workload)
    return r
