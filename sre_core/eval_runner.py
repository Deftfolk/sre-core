"""The eval runner (docs/PLAN.md C1): `python -m sre_core.evals run PACK.json`.

Replays the core's generic cases and the pack's own cases against HolmesGPT with this release's real
configuration, and writes the signed result the install role's eval gate reads (render.eval_ok).

  1. the eval rendering (render.render(..., eval_url)): HolmesGPT in a pod container, the observer and
     Alertmanager both pointed at a fixtures observer, Prometheus off (cases carry their numbers in the alert and
     the fixtures); the pack's own skills next to the core's, as the install copies them;
  2. the observer in --fixtures mode on a free loopback port with a temporary token (the container reaches it as
     host.containers.internal:<port>). It starts before HolmesGPT with every route any case uses, so the
     toolsets' prerequisites pass; then each case's fixtures replace the directory before its runs;
  3. one temporary HolmesGPT container from the image: read-only root, /tmp on tmpfs, non-root, no capabilities,
     the rendered config mounted read-only, the model endpoint from the product's model.env passed through a 0600
     env file deleted right after `podman run` (never argv), a random HOLMES_API_KEY;
  4. alert cases run through the bridge's streamed investigation with tool approval on (a paused write is only
     recorded, never approved or run); question cases through the plain /api/chat call. Prompts come from the bridge's own
     prompting module, loaded for this pack the way production loads it ($SRE_PACK_FILE);
  5. graded (evals.grade), a majority over the runs, summarized and HMAC-signed over render.gate_sha (the
     production rendering's checksum), the model and the image. The container is always removed and the observer
     always stopped.

A run limited to some cases (--case) is partial: its gate_sha is "partial-run" and it is written to partial.json,
so it can never open the gate. Exit 0 when the pass rate reaches the pack's minimum (never below 0.8), 1 below it,
2 when the eval could not run. Spend: about runs x cases x (3-15) model calls.
Standard library only (podman through subprocess).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from . import eval_prometheus as ep
from . import evals, render
from .bridge.lib import writes
from . import pack as packs

CORE = Path(__file__).resolve().parent.parent
FINGERPRINT = "e0e0e0e0e0e0e0e0"
HEADER_DIR = "/var/lib/sre-secrets/observer"     # where the pod mounts the observer header (render: OBSERVER_HEADER)
HOLMES_PORT = 5050
HOLMES_USER = "65534:65534"
OBSERVER_WAIT = 20
HOLMES_WAIT = 300
HOLMES_TIMEOUT = 900
PROMETHEUS_WAIT = 90
ASKER = "eval"
TOOL_OK = {"success", "no_data"}                  # a question run is grounded as the bridge counts it (lib/llm.py)
PARTIAL = "partial-run"


class EvalError(RuntimeError):
    """The eval could not run (exit 2); the message never holds a secret."""


# ── the real world (tests replace these) ────────────────────────────────────────────────────────────────────

def _podman(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=300, check=False)


def _spawn(argv: list[str], env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def holmes_sender(base: str, api_key: str, timeout: float = HOLMES_TIMEOUT) -> tuple[Callable, Callable]:
    """(stream, chat) against a HolmesGPT server: stream(body) yields its server-sent events (the bridge's
    streamed run), chat(body) returns the plain /api/chat answer."""
    def request(body: dict[str, Any], accept: str) -> urllib.request.Request:
        return urllib.request.Request(f"{base}/api/chat", method="POST", data=json.dumps(body).encode(),
                                      headers={"Content-Type": "application/json", "Accept": accept,
                                               "X-API-Key": api_key})

    def stream(body: dict[str, Any]) -> Iterator[tuple[str, dict]]:
        with urllib.request.urlopen(request(body, "text/event-stream"), timeout=timeout) as resp:
            yield from writes.sse_events(resp)

    def chat(body: dict[str, Any]) -> Any:
        with urllib.request.urlopen(request(body, "application/json"), timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    return stream, chat


def bridge_prompts(pack_file: Path) -> Any:
    """The bridge's prompting module, configured for this pack exactly as the pod configures it."""
    os.environ[packs.ENV] = str(pack_file)
    from .bridge import prompting
    from .bridge.lib import config as cfg
    if Path(cfg.PACK_FILE).resolve() != Path(pack_file).resolve():
        raise EvalError("the bridge's prompts are already loaded for another pack in this process")
    return prompting


@dataclass
class Deps:
    podman: Callable[[list[str]], subprocess.CompletedProcess] = _podman
    spawn: Callable[[list[str], dict[str, str]], Any] = _spawn
    healthy: Callable[[str], bool] = _healthy
    sender: Callable[[str, str], tuple[Callable, Callable]] = holmes_sender
    prompts: Callable[[Path], Any] = bridge_prompts
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    say: Callable[[str], None] = field(default=lambda line: print(line, file=sys.stderr, flush=True))


# ── pieces ──────────────────────────────────────────────────────────────────────────────────────────────────

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines (comments and blanks skipped, one pair of surrounding quotes removed)."""
    out = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[k] = v
    return out


def write_private(path: Path, text: str) -> None:
    """0600, written beside and renamed into place."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def eval_files(pack: Any, pack_dir: Path, eval_url: str) -> dict[str, str]:
    """What the HolmesGPT container mounts at render.CONFIG_DIR: the eval rendering of holmes/ and skills/,
    with the pack's own skills copied over the core's (as the install does)."""
    files = {rel: text for rel, text in render.render(pack, pack_dir, eval_url).items()
             if rel.startswith(("holmes/", "skills/"))}
    own = pack_dir / pack["paths"]["skills"]
    for f in sorted(own.rglob("*")) if own.is_dir() else []:
        if f.is_file() and "__pycache__" not in f.parts:
            files[f"skills/{f.relative_to(own)}"] = f.read_text()
    return files


# The routes HolmesGPT's toolset prerequisite checks call. HolmesGPT re-checks them while it runs, not only at start,
# so every case keeps answering them (with empty lists unless the case has its own): a case without a sandboxes
# fixture must not leave the sandbox toolset FAILED for the cases after it. The incident memory starts empty, as the
# bridge's does: its routes answer 200 ("no incidents recorded") unless the case has fixtures.history.
PREREQUISITE_FIXTURES = {"ps.txt": "[]", "sandboxes.txt": "[]",
                         "history.json": '{"investigations": [], "state": {}}'}


def case_fixtures(case: dict[str, Any]) -> dict[str, str]:
    """What the fixtures observer holds during one case: its own files over the prerequisite routes' empty answers."""
    return {**PREREQUISITE_FIXTURES, **evals.fixture_files(case)}


def seed_fixtures(cases: list[dict[str, Any]]) -> dict[str, str]:
    """Every route any case serves (first case wins), plus the prerequisite routes' empty answers: what the fixtures
    observer holds while HolmesGPT starts and checks its toolsets' prerequisites."""
    seed: dict[str, str] = {}
    for case in cases:
        for name, text in evals.fixture_files(case).items():
            if name != "alerts.txt":
                seed.setdefault(name, text)
    for name, text in PREREQUISITE_FIXTURES.items():
        seed.setdefault(name, text)
    return seed


def swap_fixtures(directory: Path, files: dict[str, str]) -> None:
    """The directory holds exactly these files (the observer reads them per request)."""
    for p in directory.iterdir():
        p.unlink()
    for name, text in files.items():
        (directory / name).write_text(text)


def podman_run_argv(name: str, image: str, env_file: Path, config: Path, header: Path, port: int) -> list[str]:
    cd = render.CONFIG_DIR
    return ["podman", "run", "-d", "--name", name, "--read-only", "--tmpfs", "/tmp:rw,size=512m,mode=1777",
            "--user", HOLMES_USER, "--entrypoint", "python", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "2g", "--cpus", "2", "--env-file", str(env_file),
            "-p", f"127.0.0.1:{port}:{HOLMES_PORT}",
            "-e", "ENABLED_BY_DEFAULT_TOOLSETS=", "-e", "ENABLE_TELEMETRY=false", "-e", "ROBUSTA_AI=false",
            "-e", "LITELLM_LOCAL_MODEL_COST_MAP=True", "-e", "HOME=/tmp",
            "-e", f"HOLMES_CONFIGPATH_DIR={cd}/holmes", "-e", f"MODEL_LIST_FILE_LOCATION={cd}/holmes/model_list.yaml",
            "-v", f"{config}:{cd}:ro", "-v", f"{header}:{HEADER_DIR}:ro",
            "-w", "/app", image, "-u", "server.py"]        # the image's entrypoint is the CLI; the pod sets command too


def make_ask(prompts: Any, model: str, stream: Callable, chat: Callable) -> Callable[[dict], dict]:
    """ask(case) for evals.run_case: an alert case as the bridge investigates it (streamed, tool approval on; a
    paused write is recorded and never approved), a question case as /sre asks it."""
    def ask(case: dict[str, Any]) -> dict[str, Any]:
        if case.get("alert"):
            run = writes.investigate(prompts.incident_prompt(case["alert"]), {"fingerprint": FINGERPRINT, **case["alert"]},
                                     model, stream, clean=prompts.clean_answer)
            if run["outcome"] == "error":
                raise ValueError(run["answer"])
            held = run.get("pause") or {}
            return {"analysis": run["answer"], "tool_names": sorted({c["tool_name"] for c in run["tool_calls"]}),
                    "tools_ok": run["tools_ok"], "writes": [c["tool_name"] for c in held.get("calls") or []]}
        data = chat({"ask": prompts.chat_prompt(case["question"], prompts.slash_asker(ASKER)), "model": model})
        if not isinstance(data, dict):
            raise ValueError("malformed HolmesGPT answer")
        calls = [c for c in data.get("tool_calls") or [] if isinstance(c, dict)]
        return {"analysis": prompts.clean_answer(str(data.get("analysis") or "")),
                "tool_names": [str(c.get("tool_name") or "") for c in calls],
                "tools_ok": sum(str((c.get("result") or {}).get("status") or "") in TOOL_OK for c in calls),
                "writes": []}
    return ask


@contextlib.contextmanager
def case_prometheus(case: dict[str, Any], groups: list[dict[str, Any]], name: str, deps: Deps) -> Iterator[dict[str, str]]:
    """The extra fixtures files for one case's Prometheus API (sre_core.eval_prometheus): the rules with its alert
    firing, its pinned queries and, when it has series, the temporary Prometheus that holds them. That container is
    removed when the case ends, also when it fails."""
    fx = case.get("fixtures") or {}
    firing = str(((case.get("alert") or {}).get("labels") or {}).get("alertname") or "")
    extra = {ep.RULES_FILE: json.dumps(ep.rule_groups(groups, firing)),
             ep.QUERIES_FILE: json.dumps(fx.get("prometheus_queries") or {})}
    if fx.get("history"):
        extra[ep.HISTORY_FILE] = json.dumps(fx["history"])
    if not fx.get("prometheus"):
        yield extra
        return
    now = time.time()
    try:
        text, hours = ep.openmetrics(ep.series(fx, now), now)
        ep.start(name, json.loads((CORE / "images.json").read_text())["prometheus"], text, hours, deps.podman)
        deadline = deps.clock() + PROMETHEUS_WAIT
        while not ep.ready(name, deps.podman):
            if deps.clock() >= deadline:
                raise EvalError(f"{case.get('name')}: the eval Prometheus was not ready within {PROMETHEUS_WAIT}s")
            deps.sleep(0.5)
        yield {**extra, ep.CONTAINER_FILE: name}
    finally:
        ep.stop(name, deps.podman)


def _wait(deps: Deps, url: str, seconds: float, what: str, proc: Any = None, container: str = "") -> None:
    deadline = deps.clock() + seconds
    while not deps.healthy(url):
        if proc is not None and proc.poll() is not None:
            raise EvalError(f"{what} exited before it answered")
        if container and deps.podman(["podman", "inspect", "-f", "{{.State.Running}}", container]).stdout.strip() == "false":
            tail = deps.podman(["podman", "logs", "--tail", "15", container])
            raise EvalError(f"{what} exited before it answered: {((tail.stdout or '') + (tail.stderr or '')).strip()[-600:]}")
        if deps.clock() >= deadline:
            raise EvalError(f"{what} did not answer /healthz within {seconds:.0f}s")
        deps.sleep(1)


def _stop(proc: Any) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


# ── the run ─────────────────────────────────────────────────────────────────────────────────────────────────

def run(pack_file: Path, *, image: str, model_env: Path, runs: int | None = None, names: list[str] | None = None,
        key_file: Path | None = None, out: Path | None = None, deps: Deps | None = None) -> int:
    deps = deps or Deps()
    pack_file = Path(pack_file).resolve()
    pack, pack_dir = packs.load(pack_file), pack_file.parent
    if pack["schema"] != packs.SCHEMA_V2:
        raise EvalError("the eval needs an sre-pack/v2 pack")
    if "@sha256:" not in (image or ""):
        raise EvalError("--image must be pinned by digest (…@sha256:…)")
    endpoint = read_env_file(model_env)
    missing = [k for k in ("OPENAI_API_BASE", "OPENAI_API_KEY") if not endpoint.get(k)]
    if missing:
        raise EvalError(f"{model_env} lacks {', '.join(missing)}")
    runs = int(runs or pack["eval"].get("runs") or 3)
    if runs < 1:
        raise EvalError("--runs must be at least 1")
    names = list(names or [])
    cases = (evals.load_cases(evals.CORE_CASES, names or None, {"TOOL_PREFIX": pack["holmes"].get("tool_prefix", "sre")},
                              evals.integrations_on(pack))
             + evals.load_cases(pack_dir / pack["eval"]["cases"], names or None))
    unknown = sorted(set(names) - {c["name"] for c in cases})
    if unknown:
        raise EvalError(f"no such case: {', '.join(unknown)}")
    if not cases:
        raise EvalError("no eval cases (the core's and the pack's eval.cases are empty)")
    key = key_file.read_bytes().strip() if key_file else b""
    if key_file and not key:
        raise EvalError(f"{key_file} is empty")
    gate = render.gate_sha(pack, pack_dir)
    model = pack["holmes"]["model"]                  # sent with every request, as the bridge sends config.yaml's
    label = endpoint.get("SRE_MODEL") or model       # what the result records (the model behind the name)
    prompts = deps.prompts(pack_file)

    run_now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    groups = ep.groups_from(render.render(pack, pack_dir))     # the rules Prometheus would load (core's + pack's)
    prom_name = f"sre-eval-prometheus-{os.getpid()}"
    obs_port, holmes_port = free_port(), free_port()
    name = f"sre-eval-holmes-{os.getpid()}"
    holmes_key = secrets.token_hex(24)
    results: list[dict[str, Any]] = []
    observer, container = None, False
    with tempfile.TemporaryDirectory(prefix="sre-eval-") as tmp:
        tmpd = Path(tmp)
        os.chmod(tmpd, 0o700)
        config, fixtures, header = tmpd / "config", tmpd / "fixtures", tmpd / "observer"
        token = secrets.token_hex(32)
        write_private(tmpd / "observer.token", token)
        for rel, text in eval_files(pack, pack_dir, f"http://host.containers.internal:{obs_port}").items():
            (config / rel).parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            (config / rel).write_text(text)
            os.chmod(config / rel, 0o644)
        header.mkdir(mode=0o755)
        (header / "header").write_text(f"Authorization: Bearer {token}\n")   # a temporary token for the fixtures
        os.chmod(header / "header", 0o644)                                    # observer only: 0644 for uid 65534
        fixtures.mkdir(mode=0o700)
        swap_fixtures(fixtures, seed_fixtures(cases))
        try:
            observer = deps.spawn([sys.executable, "-m", "sre_core.observer", "--pack", str(pack_file),
                                   "--token-file", str(tmpd / "observer.token"), "--fixtures", str(fixtures),
                                   "--port", str(obs_port)],
                                  {**os.environ, "PYTHONPATH": os.pathsep.join(
                                      filter(None, [str(CORE), os.environ.get("PYTHONPATH", "")]))})
            _wait(deps, f"http://127.0.0.1:{obs_port}/healthz", OBSERVER_WAIT, "the fixtures observer", observer)
            env_file = tmpd / "holmes.env"
            lines = [f"OPENAI_API_BASE={endpoint['OPENAI_API_BASE']}", f"OPENAI_API_KEY={endpoint['OPENAI_API_KEY']}",
                     f"HOLMES_API_KEY={holmes_key}"] + ([f"SRE_MODEL={endpoint['SRE_MODEL']}"]
                                                         if endpoint.get("SRE_MODEL") else [])
            write_private(env_file, "\n".join(lines) + "\n")
            try:
                container = True                     # a failed run can still leave a container behind
                started = deps.podman(podman_run_argv(name, image, env_file, config, header, holmes_port))
            finally:
                env_file.unlink(missing_ok=True)     # the key now lives only in the container's environment
            if started.returncode != 0:
                raise EvalError(f"podman run failed: {(started.stderr or '').strip()[-300:]}")
            _wait(deps, f"http://127.0.0.1:{holmes_port}/healthz", HOLMES_WAIT, "HolmesGPT", container=name)
            stream, chat = deps.sender(f"http://127.0.0.1:{holmes_port}", holmes_key)
            ask = make_ask(prompts, model, stream, chat)
            for case in cases:
                case = ep.anchored(case, run_now)        # a case with series: its clock moves to this run
                with case_prometheus(case, groups, prom_name, deps) as extra:
                    swap_fixtures(fixtures, {**case_fixtures(case), **extra})
                    r = evals.run_case(case, runs, ask)
                why = sorted({w for x in r["results"] for w in x["why"]})
                deps.say(f"{'PASS' if r['pass'] else 'FAIL'} {r['case']} ({r['wins']}/{r['runs']})"
                         + ("" if r["pass"] or not why else f": {'; '.join(why)}"))
                results.append(r)
        finally:
            try:
                if container:
                    deps.podman(["podman", "rm", "-f", name])
            except (OSError, subprocess.SubprocessError) as exc:
                deps.say(f"eval: could not remove container {name} ({type(exc).__name__}): podman rm -f {name}")
            finally:
                _stop(observer)

    result = evals.summarize(results, PARTIAL if names else gate, label, image)
    result["failures"] = {r["case"]: sorted({w for x in r["results"] for w in x["why"]}) for r in results if not r["pass"]}
    if key:
        result = evals.sign(key, result)
    else:
        deps.say("eval: no --key-file: the result is UNSIGNED")
    out = out or Path(pack["namespace"]["state_root"]).expanduser() / "sre" / "eval" / (
        "partial.json" if names else "last.json")
    write_private(Path(out), json.dumps(result, indent=1, sort_keys=True) + "\n")
    answers = Path(out).with_suffix(".answers.json")                  # every run's answer and tools: what to fix
    write_private(answers, json.dumps(results, indent=1, sort_keys=True) + "\n")
    need = max(render.EVAL_FLOOR, float(pack["eval"]["min_pass_rate"]))
    deps.say(f"eval: {result['passed']}/{result['cases']} cases passed ({result['pass_rate']:.0%}, the gate needs "
             f"{need:.0%}){'; a partial run never opens the gate' if names else ''} -> {out} (answers: {answers.name})")
    return 0 if result["pass_rate"] >= need else 1
