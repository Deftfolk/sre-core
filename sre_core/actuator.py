"""SRE core: the actuator engine. Product-agnostic (README.md).

The ledger (`started` is written before acting: every approval runs at most once; an unreadable ledger stops
the cycle), the append-only audit log, the run lock, the outbox of outcomes, the bridge channel, the approval
read from the chat server by account ID (bot post, unedited, not a webhook, the card states the signed action,
deny wins, two-person rule), the cycle, bounded subprocess helpers and the generic workload-restart executor.

A product supplies its catalog (`cards`: the ops_actions-style module: ID_RE, verify_proposal, parse_ts,
PROPOSAL_TTL_MINUTES, describe, approve_emoji, DENY_EMOJI), its execution-time `check` and its `executor`.
Standard library only.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_EXPORT = 1_000_000
MAX_OUTPUT = 2500                      # chars of command output in an outcome
MM_ID = re.compile(r"^[a-z0-9]{26}$")
POST_SKEW = dt.timedelta(minutes=2)    # the bridge's container clock vs the host's
OUTCOME_EVENTS = ("executed", "failed", "refused", "dry-run", "interrupted")
COUNTER_WINDOW_DAYS = 60
OUTBOX_STUCK_MINUTES = 15   # an outcome the bridge keeps refusing longer than this fails the job (alerts)


def stamp(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Texts:
    """The product's words in the approval verdicts (where IDs come from, the approvals channel) and the post
    prop that ties a card to its proposal (the bridge sets it)."""
    channel: str = "approvals"
    ids_hint: str = ""
    proposal_prop: str = "sre_proposal_id"


def log(msg: str) -> None:
    print(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


class LedgerUnreadable(RuntimeError):
    """state.json exists but cannot be read: acting on would forget which approvals were used."""


def load_state(path: Path) -> dict[str, Any]:
    """The ledger. Missing = first run. Present but unreadable = stop (fail closed): starting from
    an empty ledger could execute an already-executed approval a second time."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = "{}"
    except OSError as exc:
        raise LedgerUnreadable(f"{path}: {exc}") from exc
    try:
        st = json.loads(text)
    except ValueError as exc:
        raise LedgerUnreadable(f"{path}: not JSON; repair it by hand (the audit log has every decision)") from exc
    if not isinstance(st, dict) or not all(isinstance(st.get(k, {}), dict) for k in ("done", "waiting")) \
            or not isinstance(st.get("outbox", []), list):
        raise LedgerUnreadable(f"{path}: unexpected structure")
    st.setdefault("done", {})
    st.setdefault("waiting", {})
    st.setdefault("outbox", [])
    return st


def audit(state_dir: Path, event: str, p: dict[str, Any], detail: str = "", at: dt.datetime | None = None,
          **extra: Any) -> None:
    """Append-only JSON lines: every decision the actuator takes, with the signed ids."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    rec = {"at": stamp(at or dt.datetime.now(dt.timezone.utc)), "event": event, "id": p.get("id"),
           "action": p.get("action"), "params": p.get("params"), "issue": p.get("issue"),
           "requested_by": p.get("requested_by"), "detail": detail[:MAX_OUTPUT],
           **{k: p[k] for k in ("level", "trigger") if k in p},       # the guards read them (loop breaker)
           **extra}
    fd = os.open(state_dir / "audit.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")


def audited_approver(state_dir: Path, pid: str) -> str:
    """The approver's account ID for an action, from the append-only audit log (decided_by).
    Recovers outcomes recorded before approved_by was kept in state (2026-12-20)."""
    try:
        lines = (state_dir / "audit.jsonl").read_text().splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("id") == pid and rec.get("decided_by"):
            return str(rec["decided_by"])
    return ""


@contextlib.contextmanager
def run_lock(state_dir: Path):
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state_dir / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        yield False
        return
    try:
        yield True
    finally:
        os.close(fd)


class Bridge:
    def __init__(self, io, container: str, script: str) -> None:
        self.io, self.container, self.script = io, container, script

    def _call(self, flag: str, payload: dict[str, Any] | None = None) -> Any:
        argv = ["podman", "exec", *(["-i"] if payload is not None else []), self.container,
                "python", self.script, flag]
        try:
            proc = self.io.run(argv, input=json.dumps(payload) if payload is not None else None, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"bridge {flag}: {type(exc).__name__}") from exc
        out = (proc.stdout or "")[:MAX_EXPORT].strip().splitlines()
        try:
            data = json.loads(out[-1]) if out else None
        except ValueError:
            data = None
        if proc.returncode != 0 or data is None:
            err = data.get("error") if isinstance(data, dict) else (proc.stderr or "").strip()[-300:]
            raise RuntimeError(f"bridge {flag}: exit {proc.returncode}: {err}")
        return data

    def export(self) -> list[dict[str, Any]]:
        data = self._call("--actions-export")
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def propose(self, req: dict[str, Any]) -> dict[str, Any]:
        return self._call("--actions-propose", req)

    def outcome(self, o: dict[str, Any]) -> bool:
        try:
            return bool(self._call("--actions-outcome", o).get("recorded"))
        except RuntimeError as exc:
            log(f"outcome {o.get('id')} not delivered yet: {exc}")
            return False


class MMUnavailable(RuntimeError):
    """Mattermost could not be asked (down, timeout, auth): the proposal waits, it is not decided."""


class Mattermost:
    """Read-only Mattermost REST client with the actuator's own bot token (a 0600 file)."""

    def __init__(self, io, token: str, url: str) -> None:
        self.io, self.token, self.url = io, token, url.rstrip("/")
        self._me: str | None = None

    def get(self, path: str) -> Any:
        if not self.token:
            raise MMUnavailable("no Mattermost bot token installed")
        try:
            return self.io.http("GET", f"{self.url}/api/v4{path}", token=self.token, timeout=15)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise MMUnavailable(f"GET {path.split('?')[0]}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise MMUnavailable(f"GET {path.split('?')[0]}: {type(exc).__name__}") from exc

    def bot_id(self) -> str:
        """The account the bridge posts proposals as: the owner of this token (the server says so)."""
        if self._me is None:
            me = self.get("/users/me") or {}
            self._me = str(me.get("id") or "") if isinstance(me, dict) else ""
        return self._me


@dataclass
class Decision:
    state: str                          # approved | denied | pending | expired | invalid
    why: str
    by: str = ""                        # approver account ID
    at: dt.datetime | None = None       # when the approving reaction was made (server time)


def _ms(v: Any) -> dt.datetime | None:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        return None
    return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc)


def card_text_matches(p: dict[str, Any], message: str, cards) -> bool:
    """The card's first line is the signed proposal's description and it names that action's approve
    reaction (bridgelib.approvals.Actions.message / how_to_decide)."""
    return (message.startswith(f":warning: **Action proposed:** {cards.describe(p)}\n")
            and f"**Approvers:** react :{cards.approve_emoji(p['action'])}: to approve" in message)


def mm_decision(mm: Mattermost, cfg: dict[str, Any], p: dict[str, Any], post_id: str, now: dt.datetime,
                cards, texts: "Texts") -> Decision:
    """What the founder decided on the proposal post — read from Mattermost, never from the bridge.
    Raises MMUnavailable when Mattermost cannot be asked."""
    approvers = set(cfg.get("approver_ids") or [])
    if not approvers:
        return Decision("invalid", f"no approver account IDs configured{texts.ids_hint}")
    channel = cfg.get("decisions_channel_id") or ""
    if not MM_ID.match(channel):
        return Decision("invalid", f"the {texts.channel} channel ID is not configured{texts.ids_hint}")
    if not MM_ID.match(post_id or ""):
        return Decision("invalid", "the bridge recorded no proposal post")
    created, expires = cards.parse_ts(p["created_at"]), cards.parse_ts(p["expires_at"])
    bot = mm.bot_id()
    post = mm.get(f"/posts/{post_id}")
    if not isinstance(post, dict):
        return Decision("invalid", "the proposal post does not exist (deleted?)")
    if post.get("id") != post_id or (post.get("props") or {}).get(texts.proposal_prop) != p["id"]:
        return Decision("invalid", "the post does not carry this proposal's id")
    if not MM_ID.match(bot) or post.get("user_id") != bot:
        return Decision("invalid", "the proposal post was not made by the bot account")
    if (post.get("props") or {}).get("from_webhook"):
        # The bridge posts cards through the API; the ops incoming webhook also posts as the bot, so whoever
        # holds its URL could post a look-alike card.
        return Decision("invalid", "the proposal post came through an incoming webhook, not the bot's API")
    if not card_text_matches(p, str(post.get("message") or ""), cards):
        # An approver approves what the card SAYS: it must name the signed action and its approve reaction
        # exactly as the bridge renders them (bridgelib.approvals.Actions.message), so a bridge that signs
        # one action cannot get it approved under a card describing another.
        return Decision("invalid", "the proposal post does not state the signed action as the bridge renders it")
    if post.get("channel_id") != channel or post.get("root_id"):
        return Decision("invalid", f"the proposal post is not a top-level {texts.channel} post")
    if post.get("edit_at") != 0 or post.get("delete_at") != 0:
        return Decision("invalid", "the proposal post was edited or deleted")
    posted = _ms(post.get("create_at"))
    if posted is None or not created - POST_SKEW <= posted < expires:
        return Decision("invalid", "the proposal post was not made inside the proposal's window")
    reactions = mm.get(f"/posts/{post_id}/reactions") or []
    if not isinstance(reactions, list):
        raise MMUnavailable("reactions: unexpected response")
    start = max(posted, created)
    mine = [(r, _ms(r.get("create_at"))) for r in reactions if isinstance(r, dict)
            and r.get("post_id") == post_id and not r.get("delete_at") and r.get("user_id") in approvers]
    mine = [(r, t) for r, t in mine if t is not None and t >= start]
    approve = cards.approve_emoji(p.get("action"))
    denied = sorted(((t, r["user_id"]) for r, t in mine if r.get("emoji_name") == cards.DENY_EMOJI))
    if denied:
        return Decision("denied", f"denied by approver {denied[0][1]} at {stamp(denied[0][0])}",
                        denied[0][1], denied[0][0])
    requester = str(p.get("requested_by") or "")      # signed field: an account ID or "host-cli"
    two_person = len(approvers) >= 2
    approvals = sorted((t, r["user_id"]) for r, t in mine if r.get("emoji_name") == approve and t < expires)
    counted = [(t, u) for t, u in approvals if not (two_person and requester and u == requester)]
    if counted:
        return Decision("approved", f"approved by {counted[0][1]} at {stamp(counted[0][0])}",
                        counted[0][1], counted[0][0])
    if now >= expires:
        why = f"not approved within the proposal's {cards.PROPOSAL_TTL_MINUTES}-minute window"
        if approvals:
            why += " (two-person rule: the requester's own approval does not count)"
        return Decision("expired", why)
    wrong = sorted({str(r.get("emoji_name")) for r, _ in mine} - {approve, cards.DENY_EMOJI})
    if wrong:
        return Decision("pending", f"waiting for an approver's :{approve}: (:{wrong[0]}: does not approve "
                                   f"a {str(p.get('action')).replace('_', ' ')})")
    return Decision("pending", "waiting for an approver's reaction")


def approval(pair: dict[str, Any], cfg: dict[str, Any], key: bytes, now: dt.datetime, mm: Mattermost, cards,
             texts: "Texts") -> tuple[str, str, Decision | None]:
    """The product-agnostic part of an execution-time check: a valid signed proposal within its lifetime
    ceiling, approved on the chat server. ('approved' | 'refuse' | 'wait' | 'pending', why, decision)."""
    p = pair.get("proposal") or {}
    if not cards.ID_RE.match(str(p.get("id") or "")) or not cards.verify_proposal(key, p):
        return "refuse", "proposal signature invalid", None
    try:
        created, expires = cards.parse_ts(p["created_at"]), cards.parse_ts(p["expires_at"])
    except (KeyError, ValueError):
        return "refuse", "unreadable timestamps", None
    if expires - created > dt.timedelta(minutes=cards.PROPOSAL_TTL_MINUTES):
        return "refuse", f"proposal lifetime exceeds the {cards.PROPOSAL_TTL_MINUTES}-minute ceiling", None
    try:
        d = mm_decision(mm, cfg, p, str(pair.get("post_id") or ""), now, cards, texts)
    except MMUnavailable as exc:
        return "wait", f"Mattermost: {exc}", None
    if d.state == "pending":
        return "pending", d.why, d
    if d.state != "approved":
        return "refuse", d.why, d
    return "approved", "", d


def _tail(proc) -> str:
    return ((proc.stdout or "") + (proc.stderr or ""))[-MAX_OUTPUT:]


def _run(io, argv: list[str], timeout: float, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Every command has a timeout; a timeout becomes a failed result (rc 124), never a hang."""
    try:
        return io.run(argv, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"TIMEOUT after {int(timeout)} s: {' '.join(argv[:4])}")


def _logged(io, state_dir: Path, name: str, argv: list[str], cwd: Path, timeout: float):
    proc = _run(io, argv, timeout, cwd)
    runs = state_dir / "runs"
    runs.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(runs / f"{io.now():%Y%m%dT%H%M%SZ}-{name}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write((proc.stdout or "") + (proc.stderr or ""))
    return proc


def restart_sandbox(io, name: str, poll: float, cli: Path) -> tuple[str, str]:
    """An agent that runs as an OpenShell sandbox: restart its sandbox (the pinned CLI wrapper `cli`), never its
    old pod (stopped on purpose; starting it would run a second copy of the agent on the same tokens)."""
    listed = _run(io, [str(cli), "sandbox", "list", "--all-workspaces", "-o", "json"], 60)
    try:
        hits = [x for x in json.loads(listed.stdout or "{}").get("sandboxes") or [] if x.get("name") == name]
    except ValueError:
        hits = []
    if len(hits) != 1:
        return "failed", f"openshell sandbox {name}: {'ambiguous across workspaces' if hits else 'not found'}"
    ws = ["--workspace", str(hits[0].get("workspace") or "default")]
    for verb in ("stop", "start"):
        proc = _run(io, [str(cli), "sandbox", verb, name, *ws], 300)
        if proc.returncode != 0:
            return "failed", f"openshell sandbox {verb} {name}: exit {proc.returncode}\n{_tail(proc)}"
    out = ""
    for _ in range(40):
        out = _run(io, [str(cli), "sandbox", "get", name, *ws], 30).stdout
        if re.search(r"Phase:\s+Ready", out):
            return "executed", f"openshell sandbox restart {name}: Ready again"
        io.sleep(poll)
    phase = (re.search(r"Phase:\s+(\S+)", out) or [None, "unknown"])[1]
    return "failed", f"openshell sandbox restart {name} returned, but the sandbox is {phase}"


def _pod_state(io, pod: str) -> str:
    return _run(io, ["podman", "pod", "inspect", pod, "--format", "{{.State}}"], 30).stdout.strip()


def restart_podman_pod(io, pod: str, poll: float = 3.0) -> tuple[str, str]:
    proc = _run(io, ["podman", "pod", "restart", pod], 300)
    if proc.returncode != 0:
        return "failed", f"podman pod restart {pod}: exit {proc.returncode}\n{_tail(proc)}"
    state = ""
    for _ in range(20):
        state = _pod_state(io, pod)
        if state == "Running":
            return "executed", f"podman pod restart {pod}: pod Running again"
        io.sleep(poll)
    return "failed", f"podman pod restart {pod} returned, but the pod is {state or 'unknown'}"


def restart_workload(io, lock_program: Path, lock: Path, pod: str, pid: str, poll: float, sandboxed: frozenset[str],
                     cli: Path) -> tuple[str, str]:
    """Restart a workload under the deploy lock: a Podman pod, or for a sandboxed agent its sandbox (and its pod
    too when that pod still runs, i.e. it hosts more than the agent)."""
    dl = [sys.executable, "-I", str(lock_program)]
    owner = ["--owner", str(os.getpid())]          # a launchd job has no ansible-playbook ancestor
    got = _run(io, [*dl, "acquire", "--lock", str(lock), *owner, "--wait", "5", "--what",
                    f"ops-actuator restart_pod {pod} ({pid})"], 60)
    if got.returncode != 0:
        return "failed", f"deploy lock not acquired: {got.stdout.strip()[-300:]}"
    try:
        if pod not in sandboxed:
            return restart_podman_pod(io, pod, poll)
        outcome, detail = restart_sandbox(io, pod, poll, cli)
        if outcome != "executed" or _pod_state(io, pod) != "Running":
            return outcome, detail
        outcome2, detail2 = restart_podman_pod(io, pod, poll)
        return outcome2, f"{detail}; {detail2}"
    finally:
        _run(io, [*dl, "release", "--lock", str(lock), *owner], 60)


def _outcome(st: dict[str, Any], pid: str, status: str, detail: str, approved_by: str = "",
             now: dt.datetime | None = None) -> None:
    """Queue an outcome for the bridge. `approved_by` (the approver's account ID) is part of the bridge
    contract for every approved outcome (executed / failed / dry-run / interrupted); `queued_at` is
    kept across re-queues so a delivery that never succeeds is noticed."""
    old = next((o for o in st["outbox"] if o.get("id") == pid), {})
    st["outbox"] = [o for o in st["outbox"] if o.get("id") != pid]
    entry = {"id": pid, "status": status, "detail": detail[:MAX_OUTPUT],
             "queued_at": old.get("queued_at") or stamp(now or dt.datetime.now(dt.timezone.utc))}
    if approved_by:
        entry["approved_by"] = approved_by
    st["outbox"].append(entry)


def stuck_outcomes(st: dict[str, Any], now: dt.datetime) -> list[str]:
    cutoff = stamp(now - dt.timedelta(minutes=OUTBOX_STUCK_MINUTES))
    return [o["id"] for o in st["outbox"] if o.get("queued_at", cutoff) < cutoff]


def action_counters(state_dir: Path, now: dt.datetime, actions: tuple[str, ...], metric_prefix: str = "sre") -> str:
    """Outcomes per action over the last COUNTER_WINDOW_DAYS from audit.jsonl, as Prometheus textfile
    metrics: the evidence the earned-autonomy criteria are checked against."""
    cutoff = stamp(now - dt.timedelta(days=COUNTER_WINDOW_DAYS))
    counts: dict[tuple[str, str], int] = {(a, o): 0 for a in actions for o in OUTCOME_EVENTS}
    try:
        lines = (state_dir / "audit.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        key = (str(rec.get("action")), str(rec.get("event")))
        if key in counts and str(rec.get("at", "")) >= cutoff:
            counts[key] += 1
    name = f"{metric_prefix}_action_outcomes"
    out = [f"# HELP {name} Guarded-action outcomes in the last {COUNTER_WINDOW_DAYS} days (audit.jsonl).",
           f"# TYPE {name} gauge"]
    out += [f'{name}{{action="{a}",outcome="{o}"}} {n}' for (a, o), n in sorted(counts.items())]
    return "\n".join(out) + "\n"


def cycle(io, *, bridge: Bridge, gates, cfg: dict[str, Any], key: bytes, state_dir: Path, mm: Mattermost,
          check, executor, describe, policy_source: str, save, dry_run: bool = False) -> list[str]:
    """One pass: every exported proposal is checked (the product's `check`), executed at most once (`executor`;
    the ledger records `started` before acting) and its outcome queued back to the bridge."""
    report: list[str] = []
    state_path = state_dir / "state.json"
    st = load_state(state_path)              # unreadable: raises, nothing is evaluated or executed
    now = io.now()
    # A `started` entry seen by a NEW cycle never finished: this cycle holds the run lock, so the
    # run that wrote it is gone. Report it; never re-run it (at most once).
    for pid, rec in st["done"].items():
        if rec.get("status") == "started" and not dry_run:
            rec.update(status="interrupted", detail="the actuator stopped mid-action; check the stack by hand")
            _outcome(st, pid, "interrupted", rec["detail"], rec.get("approved_by", ""), now)
            save(state_path, st)
    pairs = bridge.export()
    for pair in pairs:
        p = pair.get("proposal") or {}
        pid = str(p.get("id") or "")
        if pid in st["done"]:
            if not any(o["id"] == pid for o in st["outbox"]) and st["done"][pid].get("status") != "started":
                _outcome(st, pid, st["done"][pid]["status"], st["done"][pid].get("detail", ""),
                         st["done"][pid].get("approved_by") or audited_approver(state_dir, pid), now)  # bridge lost it
            continue
        verdict, why, d = check(pair, cfg, key, now, gates, mm)
        if dry_run:
            report.append(f"{pid} {p.get('action')} {p.get('params')}: {verdict} — {why}")
            continue
        if verdict == "pending":
            report.append(f"{pid}: {why}")
            continue
        if verdict == "wait":
            if st["waiting"].get(pid) != why:
                audit(state_dir, "waiting", p, why, at=now)
                st["waiting"][pid] = why
                save(state_path, st)
            report.append(f"{pid}: waiting — {why}")
            continue
        st["waiting"].pop(pid, None)
        decided = {"decided_by": d.by if d else "", "decided_at": stamp(d.at) if d and d.at else ""}
        if verdict == "refuse":
            status, detail = "refused", f"refused at execution time: {why}"
        elif cfg["mode"] == "dry-run":
            status, detail = "dry-run", f"DRY-RUN ({policy_source} mode): all gates open; would {describe(p)}"
        else:
            st["done"][pid] = {"status": "started", "at": stamp(now), "approved_by": decided["decided_by"]}
            save(state_path, st)            # before acting: never twice, even after a crash
            audit(state_dir, "started", p, why, at=now, **decided)
            try:
                status, detail = executor(io, gates, cfg, state_dir, p, decided)
            except Exception as exc:  # noqa: BLE001 — record, never retry
                status, detail = "failed", f"actuator error: {type(exc).__name__}: {exc}"
        st["done"][pid] = {"status": status, "at": stamp(io.now()), "detail": detail[:MAX_OUTPUT],
                           "approved_by": decided["decided_by"]}
        _outcome(st, pid, status, detail, decided["decided_by"], io.now())
        audit(state_dir, status, p, detail, at=io.now(), **decided)
        report.append(f"{pid}: {status} — {detail.splitlines()[0] if detail else ''}")
        save(state_path, st)
    if not dry_run:
        for o in st["outbox"]:                    # queued before approved_by existed: recover it
            if not o.get("approved_by") and o.get("status") != "refused":
                who = st["done"].get(o["id"], {}).get("approved_by") or audited_approver(state_dir, o["id"])
                if who:
                    o["approved_by"] = who
        st["outbox"] = [o for o in st["outbox"] if not bridge.outcome(o)]
        live = {str((x.get("proposal") or {}).get("id")) for x in pairs}
        st["waiting"] = {k: v for k, v in st["waiting"].items() if k in live}
        cutoff = stamp(now - dt.timedelta(days=30))
        st["done"] = {k: v for k, v in st["done"].items() if v.get("at", "") >= cutoff}
        save(state_path, st)
        for pid in stuck_outcomes(st, now):
            report.append(f"OUTBOX-STUCK {pid}: the bridge has refused this outcome for over "
                          f"{OUTBOX_STUCK_MINUTES} min (see the log); the founder never saw the result")
    return report
