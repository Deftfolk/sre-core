#!/usr/bin/env python3
"""The chat bridge: HolmesGPT incident investigations, health checks and conversations for one product.

Deterministic glue around an investigate-only agent. WHAT the model is asked lives in prompting.py
(hashed into the eval gate); the bridgelib package decides when to ask and where answers go. This
file is only the entrypoint: the loop (tick, relay, heartbeat, lock) and the CLI.

Layout (bridgelib/, dependencies point one way, top to bottom; nothing imports this file):
  config         every environment variable and tunable (tests patch it here)
  common         log, time, HTTP, private atomic writes, text neutralisers
  telemetry      the bridge's own metrics            store     state files, records, corrupt-file handling
  identity       Mattermost account-ID roles          github    the incidents App: issues, token refresh
  llm            one HolmesGPT run (explicit model)   paging    webhook posts, the critical relay
  slash          /sre (Chat: guardrails, delivery)    incident  alerts → issues → investigations
  health         health checks and the digest         websocket minimal RFC 6455 client
  approvals      guarded-action proposals (D6)        conversations  DMs/@sre threads, reactions
  httpd          the /holmes and /metrics servers

  --loop (the pod's mode; holds bridge.lock): one tick every LOOP_SECONDS, in this order, each step
      in its own try block so no failure delays or skips the next:
        1. critical relay: every severity="critical" alert (any team) is posted once with @channel
           to CHATOPS_CRITICAL_CHANNEL (alertname, severity, team, start: never annotations or logs),
           and once more when it is gone from Alertmanager. No LLM, no GitHub: a GitHub or HolmesGPT
           outage never delays a page. It runs again before every HolmesGPT run of the tick.
        2. incidents: any team but the ones another agent owns (pack routing.delegated_teams); app-owned
           alerts get an issue labelled owner:<repo> and a handoff in the engineering channel,
           severity warning|critical, not Watchdog → one PRIVATE issue per
           alert fingerprint (marker `<!-- alert-fp: <fp> -->`) → HolmesGPT investigates → its answer
           as an issue comment. At most MAX_RUNS_PER_TICK HolmesGPT runs per tick (the rest wait for
           the next tick); the heartbeat is written before each run. Before the process's FIRST run
           the bridge waits up to HOLMES_READY_WAIT_SECONDS (60) for HolmesGPT's /healthz, relaying
           meanwhile; not healthy = the runs wait for the next tick (no attempt spent). A failed run is retried
           (INVESTIGATION_ATTEMPTS, backing off). Over the daily cap the issue is still opened and the
           investigation waits for budget. A new ET day adds a short "still firing" note. A silenced or
           inhibited alert is still firing (never resolved). Gone from Alertmanager: the issue is
           closed, then commented (each step once). Fires again: the issue is reopened; re-investigated
           only after REINVESTIGATE_COOLDOWN_HOURS.
        3. health checks at 08:45 and 16:50 ET on weekdays (slot marked before the run, at most
           HEALTH_ATTEMPTS runs per slot, counted against the daily cap) on the rolling issue
           "[health] YYYY-MM-DD"; older open [health] issues are closed.
        4. the weekday digest in the decisions channel.
      State is saved after every side effect. A state file that cannot be parsed is moved aside
      (<name>.corrupt-<ts>), logged and counted; actions.json fails closed instead.
  --health-check pre-open|post-close|auto: one health check now (takes bridge.lock).

Watch the watcher (--loop only): Prometheus text on :METRICS_PORT (names take the pack's metric prefix):
  <prefix>_bridge_investigations_total{kind,outcome}   kind incident|health; outcome ok|ungrounded|error
  <prefix>_bridge_holmes_errors_total                  HolmesGPT calls that failed (no answer)
  <prefix>_bridge_tick_errors_total                    tick steps that raised
  <prefix>_bridge_relay_errors_total                   critical relay runs that raised
  <prefix>_bridge_state_corrupt_total                  state files found unreadable (moved aside)
  <prefix>_bridge_last_tick_timestamp_seconds          end of the last loop iteration (also when idle)
  <prefix>_bridge_daily_cap_reached                    1 when today's investigation cap is used up
  <prefix>_bridge_disabled                             1 while the kill switch file exists
  <prefix>_bridge_conversations_total{outcome}         Mattermost conversations; outcome ok|error|busy|
                                                       limited|disabled|denied
Counters reset when the container restarts (Prometheus increase() handles that).

ChatOps (Mattermost, optional — every feature is off unless its env var is set). GitHub issues stay
the record; Mattermost only mirrors. People are Mattermost ACCOUNT IDS resolved at deploy
(scripts/mm_ids.py → CHATOPS_OWNER_IDS / CHATOPS_OPERATOR_IDS / CHATOPS_VIEWER_IDS): owners and
operators may ask, owners approve, viewers and everyone else are refused. Empty = nobody (fail closed).
  notify (MATTERMOST_WEBHOOK_URL): after each investigation / health check, a short summary + the
      issue link in the webhook's channel (ops).
  /sre <question> (MATTERMOST_SLASH_TOKEN; route /holmes on :CHATOPS_SLASH_PORT, pod network only):
      constant-time token check, account-ID allowlist, only in CHATOPS_CHANNELS or a direct message,
      kill switch, hourly rate limit, one question at a time, chat daily cap.
  conversations (MATTERMOST_BOT_TOKEN + CHATOPS_CONVERSATIONS=1): the Mattermost WebSocket; a DM to
      @sre, or @sre in CHATOPS_CHANNELS (no mention needed in CHATOPS_FREE_CHANNELS), is answered in
      a thread; follow-ups keep the context (rebuilt from the thread).

Guarded actions: the bridge only REQUESTS and MIRRORS, it never
executes and never decides.
  --actions-propose (JSON on stdin; the host runs it through `podman exec`): validated against the
      allow-list (ops_actions.py), signed (proposal integrity, 30-minute expiry), posted by the bot to
      the decisions channel with the pack's proposal prop = <id>. The post id is recorded in actions.json.
  Approval = an approver's :white_check_mark: reaction on that post, deny = :x:. The bridge mirrors a
      reaction into a thread reply and records it as `bridge_decision` (advisory). The host
      ops-actuator verifies the reaction itself through the Mattermost API before acting.
  --actions-export: open proposals (no outcome, posted, recent) as JSON, for the actuator.
  --actions-outcome (JSON on stdin): the actuator's result, posted in the proposal's thread and on
      the GitHub issue.

Alerts of a delegated team belong to another agent; this bridge never touches them. Feed posts
(incidents, handoffs, health checks, the digest, "resolved") are Mattermost `silent` posts: in the
channel, notifying nobody. Only pages, decisions and answers to a person's question notify.
GitHub identity: the product's incident App (Issues only, on the incident repo only). Alert text is
untrusted: it is fenced, @-mentions and HTML comments are neutralised, and Holmes is told it is
data. Model output loses images and off-host links before it is posted. Tokens are never logged.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import sys
import time
import urllib.error
from pathlib import Path
from typing import Any, Callable

from . import prompting as pr  # noqa: E402
from .lib import (  # noqa: E402
    approvals,
    common,
    conversations,
    github,
    health,
    httpd,
    incident,
    llm,
    paging,
    store,
    telemetry,
)
from .lib import config as cfg  # noqa: E402

# scripts/eval_holmes.py builds its prompts through these (the same functions the bridge uses).
holmes_prompt = pr.incident_prompt
chat_prompt = pr.chat_prompt
turn_attribution = pr.turn_attribution


def write_heartbeat() -> None:
    """The liveness probe's file (kube/platform/holmesgpt.yaml: stale after 1200 s). Written at the
    start of every loop iteration and before every HolmesGPT run (each ≤ HOLMES_TIMEOUT)."""
    try:
        common.write_private(cfg.DATA_DIR / "heartbeat", str(int(time.time())))
    except OSError as exc:
        common.log(f"heartbeat not written: {type(exc).__name__}")


def why(exc: BaseException) -> str:
    """An exception for the log: status and path only for HTTP (never bodies: they can echo tokens)."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} on {str(exc.url or '').split('?')[0]}"
    if isinstance(exc, urllib.error.URLError):
        return f"unreachable: {exc.reason}"
    return f"{type(exc).__name__}: {exc}"


def relay(alerts: list[dict[str, Any]], chat_path: Path, metrics: telemetry.Metrics | None = None) -> None:
    """The critical relay, isolated: it never raises."""
    metrics = metrics or telemetry.METRICS
    if not cfg.MM_WEBHOOK:
        return
    try:
        posted = paging.critical_alerts(alerts, chat_path)
        if posted:
            common.log(f"critical chat posts: {posted}")
    except Exception as exc:  # noqa: BLE001 — a relay failure must not stop the tick
        metrics.relay_errors += 1
        common.log(f"critical relay failed: {why(exc)}")


# One per process: HolmesGPT is waited for (bounded) only before the bridge's first run.
HOLMES_READY = llm.ReadyGate()


def tick(gh: github.GitHub, state_path: Path, now: dt.datetime | None = None, fetch=incident.fetch_alerts, holmes=llm.run_holmes,
         heartbeat: Callable[[], None] | None = write_heartbeat, metrics: telemetry.Metrics | None = None,
         gate: llm.ReadyGate | None = None) -> None:
    """One loop iteration: critical relay FIRST, then incidents, health checks, the digest; each step
    in its own try block. Before every HolmesGPT run: heartbeat, then the relay again (fresh alerts).
    Before the process's first run: wait (bounded) for HolmesGPT's /healthz, relaying meanwhile."""
    metrics = metrics or telemetry.METRICS
    if gate is None and holmes is llm.run_holmes:    # the real server (an injected runner needs no wait)
        gate = HOLMES_READY
    current = now or dt.datetime.now(common.ET)
    chat_path = state_path.with_name(cfg.CHAT_STATE)
    alerts: list[dict[str, Any]] | None = None
    try:
        alerts = fetch()
    except Exception as exc:  # noqa: BLE001 — no alerts this tick (the dead-man's switch covers AM down)
        metrics.tick_errors += 1
        common.log(f"alerts not fetched: {why(exc)}")
    if alerts is not None:
        relay(alerts, chat_path, metrics)

    def relay_fresh() -> None:
        if cfg.MM_WEBHOOK:
            try:
                fresh = fetch()
            except Exception as exc:  # noqa: BLE001
                metrics.relay_errors += 1
                common.log(f"relay: alerts not fetched: {why(exc)}")
                return
            relay(fresh, chat_path, metrics)

    def checkpoint() -> None:
        if heartbeat:
            heartbeat()
        relay_fresh()

    def ready() -> bool:
        return gate(meanwhile=relay_fresh) if gate else True

    steps: list[tuple[str, Callable[[], Any]]] = []
    if alerts is not None:
        steps.append(("incidents", lambda: incident.incidents(gh, dry_run=False, state_path=state_path, holmes=holmes,
                                                     now=current, alerts=alerts, checkpoint=checkpoint, ready=ready)))
    steps.append(("health", lambda: health.run_health_slots(gh, state_path, current, holmes=holmes, checkpoint=checkpoint,
                                                            ready=ready)))
    steps.append(("digest", lambda: health.post_digest(state_path, current)))
    for name, step in steps:
        try:
            out = step()
            if name == "incidents":
                common.log(f"incidents: {len(out)} action(s) {out}")
        except Exception as exc:  # noqa: BLE001 — one failing step never skips the others
            metrics.tick_errors += 1
            common.log(f"{name} failed: {why(exc)}")


def take_lock(blocking: bool):
    """bridge.lock (DATA_DIR): one bridge process acts at a time (the loop holds it for its lifetime;
    a manual run exits while the loop runs). Returns the open file (keep it) or None."""
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    fh = os.fdopen(os.open(cfg.DATA_DIR / "bridge.lock", os.O_WRONLY | os.O_CREAT, 0o600), "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        fh.close()
        return None
    return fh


def loop(gh_factory: Callable[[], github.GitHub] = github.client, *, iterations: int | None = None) -> int:
    lock = take_lock(blocking=False)
    if lock is None:
        common.log("another bridge process holds bridge.lock; waiting for it")
        lock = take_lock(blocking=True)
    state_path = cfg.DATA_DIR / cfg.STATE_FILE
    store.mirror_history(state_path, store.load_state(state_path))     # history/ exists and is current from the start
    common.log(f"ops bridge loop: every {cfg.LOOP_SECONDS}s, repo {cfg.REPO}, model {llm.holmes_model() or 'UNSET'}, "
        f"metrics :{cfg.METRICS_PORT}, at most {cfg.MAX_RUNS_PER_TICK} HolmesGPT runs per tick")
    httpd.serve_metrics()
    common.log(f"chatops: notify={'on' if cfg.MM_WEBHOOK else 'off'} critical={'severity=critical' if cfg.MM_WEBHOOK else 'off'} "
        f"slash={'on' if cfg.MM_SLASH_TOKEN else 'off'} actions={'on' if approvals.actions_on() else 'off'} "
        f"conversations={'on' if conversations.conversations_on() else 'off'} people={len(cfg.ALLOWED_IDS)} approvers={len(cfg.APPROVER_IDS)}")
    if cfg.MM_SLASH_TOKEN:
        httpd.start_slash_server(state_path.with_name(cfg.CHAT_STATE))
    if cfg.MM_URL and cfg.MM_BOT_TOKEN and (conversations.conversations_on() or approvals.actions_on()):
        conversations.start_listener(state_path.with_name(cfg.CHAT_STATE))
    gh = gh_factory()                                       # one App token, refreshed near expiry
    n = 0
    try:
        while iterations is None or n < iterations:
            loop_once(lambda: gh, state_path)
            n += 1
            if iterations is None or n < iterations:
                time.sleep(cfg.LOOP_SECONDS)
    finally:
        lock.close()
    return 0


def loop_once(gh_factory: Callable[[], github.GitHub], state_path: Path, metrics: telemetry.Metrics | None = None,
              tick_fn: Callable[..., None] | None = None) -> None:
    """One --loop iteration: heartbeat, kill switch or tick, then the bridge's own metrics."""
    metrics = metrics or telemetry.METRICS
    write_heartbeat()
    metrics.disabled = int((cfg.CONFIG_DIR / "disabled").exists())
    if metrics.disabled:
        # The kill switch stops the AGENT (investigations, health checks, /sre). The critical
        # relay is deterministic — no LLM — and keeps paging: critical alerts must reach
        # the founder even while the agent is switched off.
        common.log("kill switch present; agent idle, critical relay on")
        if cfg.MM_WEBHOOK:
            try:
                relay(incident.fetch_alerts(), state_path.with_name(cfg.CHAT_STATE), metrics)
            except Exception as exc:  # noqa: BLE001 — never break the loop
                metrics.relay_errors += 1
                common.log(f"critical relay failed: {why(exc)}")
    else:
        try:
            (tick_fn or tick)(gh_factory(), state_path)
        except Exception as exc:  # noqa: BLE001 — keep the loop alive; the probe watches it
            metrics.tick_errors += 1
            common.log(f"tick failed: {why(exc)}")
    metrics.last_tick = time.time()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--loop", action="store_true", help="run forever (the pod's mode)")
    mode.add_argument("--health-check", choices=["pre-open", "post-close", "auto"])
    mode.add_argument("--actions-propose", action="store_const", const="propose", dest="actions",
                      help="Step 8: sign + post a proposal to the decisions channel (JSON on stdin; the host runs it via podman exec)")
    mode.add_argument("--actions-export", action="store_const", const="export", dest="actions",
                      help="Step 8: open posted proposals without an outcome, as JSON (for the host ops-actuator)")
    mode.add_argument("--actions-outcome", action="store_const", const="outcome", dest="actions",
                      help="Step 8: record + post the actuator's outcome (JSON on stdin)")
    mode.add_argument("--proposals-take", action="store_true",
                      help="print the queued HolmesGPT proposal requests and mark them taken (JSON; the actuator signs them)")
    mode.add_argument("--proposals-ack", nargs="+", metavar="QUEUE_ID",
                      help="remove taken requests the actuator has recorded")
    ap.add_argument("--dry-run", action="store_true", help="no GitHub writes (health: print the answer)")
    args = ap.parse_args(argv)
    if args.loop:
        return loop()
    if args.proposals_take:
        from .. import proposals
        print(json.dumps(proposals.take(cfg.DATA_DIR / cfg.PROPOSAL_QUEUE), sort_keys=True))
        return 0
    if args.proposals_ack:
        from .. import proposals
        print(json.dumps({"acked": proposals.ack(cfg.DATA_DIR / cfg.PROPOSAL_QUEUE, args.proposals_ack)}))
        return 0
    if args.actions:
        return approvals.actions_cli(args.actions)
    lock = take_lock(blocking=False)
    if lock is None:
        common.log("another bridge run holds the lock; exiting")
        return 0
    gh = github.client()
    try:
        if args.health_check:
            common.log(f"health check {health.health_check(gh, args.health_check, dry_run=args.dry_run)}")
        else:
            out = incident.incidents(gh, dry_run=args.dry_run, state_path=cfg.DATA_DIR / cfg.STATE_FILE)
            common.log(f"incidents: {len(out)} action(s) {out}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        common.log(why(exc))
        return 1
    finally:
        lock.close()
    return 0



if __name__ == "__main__":
    sys.exit(main())
