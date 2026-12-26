"""Executors and plugins (docs/PLAN.md A3).

An executor runs one approved action and returns (status, detail): status is executed | failed | refused |
dry-run. The registry maps a catalog `kind` to an executor; products add their own kinds and gates through a
plugin file inside their pack directory (`register(registry)`), loaded explicitly, never discovered.

Built-in kinds:
- `ansible_playbook`: the product's playbook for the action (pack paths.playbooks/<action>.yml), always with
  --check first; dry-run mode stops after a passing check;
- `restart_workload`: a Podman pod, or a sandboxed agent's OpenShell sandbox, under the deploy lock;
- `sandbox_resume`: set one suspended OpenShell sandbox back to Running;
- `openshell_start`: start one stopped sandbox through the gateway CLI. A Kubernetes apply is not a start;
- `holmes_resume`: refuses. The chat client resumes HolmesGPT after it re-reads the reaction;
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


def kubernetes_rollout(ctx: Context, p: dict[str, Any]) -> tuple[str, str]:
    """Roll out one Deployment by setting the restartedAt annotation (what `kubectl rollout restart` does).

    The deployment name is the catalog target. The namespace is KUBE_ROLLOUT_NAMESPACE, a narrowing of the
    account: the ServiceAccount still has to be allowed to patch that deployment. No shell, no other kinds.
    """
    import os
    import urllib.error
    import urllib.request
    target = target_of(p)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,50}", target):
        return "refused", f"{target!r} is not a deployment name this executor will roll out"
    named = ""
    if ctx.catalog is not None:
        named = str(ctx.catalog.target(str(p.get("action") or ""), target).get("namespace") or "")
    ns = named or os.environ.get("KUBE_ROLLOUT_NAMESPACE", "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", ns):
        return "refused", "the rollout namespace is unset or not a namespace name"
    if ctx.mode != "execute":
        return "dry-run", f"DRY-RUN: would roll out deployment {target} in {ns}"
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    token_path = Path(os.environ.get("KUBE_TOKEN_FILE", "/var/run/secrets/kubernetes.io/serviceaccount/token"))
    ca = Path(os.environ.get("KUBE_CA_FILE", "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"))
    if not host or not token_path.is_file():
        return "refused", "no in-cluster credentials for the rollout"
    import ssl
    body = json.dumps({"spec": {"template": {"metadata": {"annotations": {
        "kubectl.kubernetes.io/restartedAt": dt_stamp()}}}}}).encode()
    url = f"https://{host}:{port}/apis/apps/v1/namespaces/{ns}/deployments/{target}"
    req = urllib.request.Request(url, data=body, method="PATCH")
    req.add_header("Authorization", "Bearer " + token_path.read_text().strip())
    req.add_header("Content-Type", "application/strategic-merge-patch+json")
    req.add_header("Accept", "application/json")
    ctx_ssl = ssl.create_default_context(cafile=str(ca)) if ca.is_file() else ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx_ssl) as resp:
            if resp.status not in (200, 201):
                return "failed", f"rollout of {target} returned HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return "failed", f"rollout of {target} was refused (HTTP {exc.code})"
    except OSError as exc:
        return "failed", f"rollout of {target} failed ({type(exc).__name__})"
    return "executed", f"rolled out deployment {target} in {ns}"


def dt_stamp() -> str:
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sandbox_resume(ctx: Context, p: dict[str, Any]) -> tuple[str, str]:
    """Set one suspended sandbox's operatingMode back to Running.

    The catalog target is the sandbox's short name. SANDBOX_NAMESPACE is the namespace, and
    SANDBOX_RESTART_TARGETS is the only names this account may resume. A sandbox that is already
    Running is refused: resume is not a restart of a crash.
    """
    import os
    import urllib.error
    import urllib.request
    target = target_of(p)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", target):
        return "refused", f"{target!r} is not a sandbox name this executor will resume"
    ns = os.environ.get("SANDBOX_NAMESPACE", "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", ns):
        return "refused", "SANDBOX_NAMESPACE is unset or not a namespace name"
    allowed = {part for part in os.environ.get("SANDBOX_RESTART_TARGETS", "").split(",") if part}
    if target not in allowed:
        return "refused", f"{target} is not a sandbox this account is allowed to resume"
    if ctx.mode != "execute":
        return "dry-run", f"DRY-RUN: would set sandbox {target} in {ns} back to Running"
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    token_path = Path(os.environ.get("KUBE_TOKEN_FILE", "/var/run/secrets/kubernetes.io/serviceaccount/token"))
    ca = Path(os.environ.get("KUBE_CA_FILE", "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"))
    if not host or not token_path.is_file():
        return "refused", "no in-cluster credentials for the sandbox resume"
    import json as _json
    import ssl
    from urllib.parse import quote
    base = f"https://{host}:{port}"
    token = token_path.read_text().strip()
    ctx_ssl = ssl.create_default_context(cafile=str(ca)) if ca.is_file() else ssl.create_default_context()

    def call(method: str, path: str, body: bytes | None = None, content: str = "") -> tuple[int, dict]:
        req = urllib.request.Request(base + path, data=body, method=method)
        req.add_header("Authorization", "Bearer " + token)
        req.add_header("Accept", "application/json")
        if content:
            req.add_header("Content-Type", content)
        try:
            with urllib.request.urlopen(req, timeout=30, context=ctx_ssl) as resp:
                raw = resp.read()
                return resp.status, _json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            return exc.code, {}

    selector = quote(f"openshell.ai/sandbox-name={target}", safe="")
    code, listed = call("GET", f"/apis/agents.x-k8s.io/v1beta1/namespaces/{ns}/sandboxes?labelSelector={selector}")
    items = listed.get("items") or [] if code == 200 else []
    if len(items) != 1:
        return "refused", f"{target} does not match exactly one sandbox in {ns}"
    mode = str((items[0].get("spec") or {}).get("operatingMode") or "")
    if mode != "Suspended":
        return "refused", f"{target} is {mode or 'unknown'}, not Suspended"
    cr = str((items[0].get("metadata") or {}).get("name") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", cr):
        return "refused", f"the sandbox object name {cr!r} will not be patched"
    code, _ = call("PATCH", f"/apis/agents.x-k8s.io/v1beta1/namespaces/{ns}/sandboxes/{cr}",
                   _json.dumps({"spec": {"operatingMode": "Running"}}).encode(),
                   "application/merge-patch+json")
    if code not in (200, 201):
        return "failed", f"resume of {target} was refused (HTTP {code})"
    return "executed", f"set sandbox {target} in {ns} to Running"


_LIFECYCLE = Path(__file__).resolve().parents[1] / "templates" / "openshell" / "sandbox-lifecycle.sh"


def _scrub(text: str, secret: str) -> str:
    return text.replace(secret, "[redacted]") if secret else text


def openshell_start(ctx: Context, p: dict[str, Any]) -> tuple[str, str]:
    """Start one sandbox through the gateway script. The sandbox controller creates the pod; the gateway
    creates the supervisor and the bootstrap secret. Applying spec.operatingMode does neither."""
    import os
    target = target_of(p)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", target):
        return "refused", f"{target!r} is not a sandbox name this executor will start"
    allowed = {part for part in os.environ.get("SANDBOX_RESTART_TARGETS", "").split(",") if part}
    if target not in allowed:
        return "refused", f"{target} is not a sandbox this account is allowed to start"
    # OPENSHELL_CLI is the binary this pod was given. The pack path is the local-install layout and is
    # absent in a container, so it must not hide the binary that is actually on the machine.
    cli = os.environ.get("OPENSHELL_CLI", "").strip() or str(ctx.extra.get("openshell_cli") or "")
    workspace = os.environ.get("OPENSHELL_WORKSPACE", "").strip()
    gateway = os.environ.get("OPENSHELL_GATEWAY", "").strip()
    if not cli or not workspace or not gateway:
        return "refused", "the gateway client is not configured"
    if ctx.mode != "execute":
        return "dry-run", f"DRY-RUN: would start sandbox {target} in workspace {workspace} through the gateway"
    if not _LIFECYCLE.is_file():
        return "refused", "the gateway lifecycle script is not installed"
    secret = ""
    secret_file = os.environ.get("OPENSHELL_OIDC_CLIENT_SECRET_FILE", "").strip()
    if secret_file:
        file = Path(secret_file)
        if not file.is_file():
            return "refused", "the gateway client secret file is missing"
        secret = file.read_text().strip()
        if not secret:
            return "refused", "the gateway client secret file is empty"
    env = {"OPENSHELL_CLI": cli, "OPENSHELL_WORKSPACE": workspace, "OPENSHELL_GATEWAY": gateway,
           "XDG_CONFIG_HOME": str(ctx.state_dir / "openshell-home"), "HOME": str(ctx.state_dir / "openshell-home")}
    if secret:
        env["OPENSHELL_OIDC_CLIENT_SECRET"] = secret
    for key in ("OPENSHELL_GATEWAY_ENDPOINT", "OPENSHELL_OIDC_ISSUER", "OPENSHELL_OIDC_CLIENT_ID",
                "OPENSHELL_OIDC_AUDIENCE", "OPENSHELL_GATEWAY_INSECURE"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    proc = _run(ctx.io, ["sh", str(_LIFECYCLE), "start", target], 300, env)
    detail = _scrub(_tail(proc.stdout + proc.stderr), secret)
    if proc.returncode == 3:
        return "refused", detail or f"{target} is not in a phase the gateway will start"
    if proc.returncode != 0:
        return "failed", f"gateway start of {target} failed (exit {proc.returncode})\n{detail}"
    return "executed", f"started sandbox {target} in workspace {workspace} through the gateway\n{detail}"


def builtin_registry() -> Registry:
    r = Registry()
    r.executor("ansible_playbook", ansible_playbook)
    r.executor("restart_workload", restart_workload)
    r.executor("kubernetes_rollout", kubernetes_rollout)
    r.executor("sandbox_resume", sandbox_resume)
    r.executor("openshell_start", openshell_start)
    r.executor("holmes_resume", holmes_resume)
    return r


def holmes_resume(ctx: Context, p: dict[str, Any]) -> tuple[str, str]:
    """Do not run the write. The chat client posts the pause and sends tool_decisions after it re-reads the reaction."""
    target = target_of(p)
    if ctx.mode != "execute":
        return "dry-run", f"DRY-RUN: the chat client resumes HolmesGPT for {target} after it re-reads the reaction"
    return "refused", "the chat client resumes HolmesGPT after it re-reads the reaction"
