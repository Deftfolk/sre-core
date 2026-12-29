"""The incident loop: Alertmanager (suppressed alerts included) → one issue per fingerprint →
queued HolmesGPT investigations (bounded, retried) → comments, notification and the owner handoff."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import quote
from typing import Any, Callable

from .. import prompting as pr

from . import common, github, llm, paging, pause_card, store, telemetry
from . import config as cfg


def bridge_alerts(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Present alerts this bridge investigates: a severity the pack routes, not a never-investigate alert, any team
    except those another agent owns (routing.delegated_teams). Active, and also suppressed (silenced or
    inhibited): still firing, only muted."""
    out = []
    for a in alerts:
        labels = a.get("labels") or {}
        if (labels.get("severity") in cfg.SEVERITIES and team_of(labels) not in cfg.DELEGATED_TEAMS
                and labels.get("alertname") not in cfg.NEVER and a.get("fingerprint")):
            out.append(a)
    return out


SEVERITY_ORDER = {"critical": 0, "warning": 1}       # which queued investigation runs first


def plan(alerts: list[dict[str, Any]], state: dict[str, Any], day: str,
         now: dt.datetime | None = None) -> list[tuple[str, str]]:
    """[(action, fingerprint)], cheap GitHub steps first, HolmesGPT runs last:
      open        new and active: an issue, investigation queued (a suppressed new alert waits: a
                  silence is a decision; it is opened if it fires unsuppressed later)
      reopen      resolved before, active again: issue reopened (investigation queued unless the
                  last run is younger than the cool-down)
      still_firing  active or suppressed, a new ET day since the last note
      resolve     gone from Alertmanager entirely (suppressed is NOT gone); resumes a half-done resolve
      investigate a queued or failed-but-retryable investigation whose time has come (active only)"""
    now = now or dt.datetime.now(dt.timezone.utc)
    present = {a["fingerprint"]: a for a in alerts}
    actions: list[tuple[str, str]] = []
    for fp in sorted(present):
        rec = state["alerts"].get(fp)
        active = common.alert_state(present[fp]) == "active"
        if rec is None:
            if active:
                actions.append(("open", fp))
        elif rec.get("status") == "resolved":
            if active:
                actions.append(("reopen", fp))
        elif rec.get("status") == "resolving":
            actions.append(("resolve", fp))                  # finish it; a re-fire reopens next tick
        elif rec.get("last_day") != day:
            actions.append(("still_firing", fp))
    for fp, rec in sorted(state["alerts"].items()):
        if rec.get("status") in ("firing", "resolving") and fp not in present and ("resolve", fp) not in actions:
            actions.append(("resolve", fp))
    queued = []
    for fp, rec in state["alerts"].items():
        inv = rec.get("investigation") or {}
        if rec.get("status") != "firing" or fp not in present or common.alert_state(present[fp]) != "active":
            continue
        if inv.get("state") in ("pending", "retry", "running"):     # running = the process died mid-run
            due = common.parse_time(inv.get("next_at")) if inv.get("next_at") else None
            if due is None or due <= now:
                sev = str((present[fp].get("labels") or {}).get("severity") or "")
                queued.append((SEVERITY_ORDER.get(sev, len(SEVERITY_ORDER)), str(inv.get("queued_at") or ""), fp))
    actions += [("investigate", fp) for _, _, fp in sorted(queued)]   # critical first, then oldest first
    return actions


def fetch_alerts() -> list[dict[str, Any]]:
    """Every alert Alertmanager holds, suppressed ones included (status.state active|suppressed|
    unprocessed): a silenced or inhibited alert is still firing, so it is never mistaken for resolved.
    With integrations.alertmanager.also, every listed Alertmanager is read and merged by fingerprint; if any
    cannot be read, this raises, so its alerts are never mistaken for resolved either."""
    token, scheme = cfg.alertmanager_auth()
    query = "/api/v2/alerts?active=true&silenced=true&inhibited=true&unprocessed=true"
    for matcher in cfg.ALERT_SELECTOR:                  # routing.alert_selector: Alertmanager does the matching
        query += "&filter=" + quote(matcher, safe="")
    merged: dict[str, dict[str, Any]] = {}
    for base in (cfg.ALERTMANAGER, *cfg.ALERTMANAGERS_ALSO):
        data = common.http_json("GET", base.rstrip("/") + query, token, auth_scheme=scheme)
        if not isinstance(data, list):
            raise ValueError("Alertmanager returned no alert list")
        for a in data:
            if isinstance(a, dict):
                merged.setdefault(str(a.get("fingerprint") or id(a)), a)
    return list(merged.values())


def summary_of(answer: str, limit: int = 300) -> str:
    """The first sentence(s) of the answer's Summary section (or of the answer), one line."""
    text = pr.clean_answer(answer)
    m = re.search(r"summary\W*\n+(.+?)(?:\n\s*\n|\n#|$)", text, re.I | re.S)
    line = (m.group(1) if m else text).strip()
    line = re.sub(r"[#*_`>]+", "", re.sub(r"\s+", " ", line)).strip()
    return line if len(line) <= limit else line[: limit - 1] + "…"


# The owners map (pack routing.owners_file): container, pod and host-job → system. A deterministic
# fact, never the LLM's guess. The platform keeps its incidents in
# #ops; an app-owned incident is also handed to #engineering as a structured post (props) that
# points at the issue, which carries the `owner:<system>` label. The issue is the work item.
OWNERS_FILE = (cfg.PACK_FILE.parent / cfg.PACK["routing"]["owners_file"]) if "owners_file" in cfg.PACK["routing"] \
    else Path("/nonexistent")                                            # the pack's owners map (routing.owners_file)


def load_owners() -> dict[str, dict[str, str]]:
    try:
        data = json.loads(OWNERS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


OWNERS = load_owners()


def owner_of(labels: dict[str, Any], owners: dict[str, dict[str, str]] | None = None) -> str:
    """The owning system for an alert's labels; the pack's default owner when nothing more specific matches."""
    o = OWNERS if owners is None else owners
    containers, pods, jobs = o.get("containers") or {}, o.get("pods") or {}, o.get("host_jobs") or {}
    if labels.get("container") in containers:
        return containers[labels["container"]]
    if labels.get("pod") in pods:
        return pods[labels["pod"]]
    if labels.get("label") in jobs:                     # HostJobFailing: the launchd label
        return jobs[labels["label"]]
    workload = str(labels.get("workload") or "")        # synthetic probes: a pod name or <pod>-<part>
    for pod in sorted(pods, key=len, reverse=True):
        if workload == pod or workload.startswith(pod + "-"):
            return pods[pod]
    if f"{cfg.LABEL_PREFIX}{workload}" in jobs:
        return jobs[f"{cfg.LABEL_PREFIX}{workload}"]
    return cfg.DEFAULT_OWNER


def systems(owners: dict[str, dict[str, str]] | None = None) -> set[str]:
    """Every system named in the owners map."""
    o = OWNERS if owners is None else owners
    return {v for section in o.values() if isinstance(section, dict) for v in section.values()}


def team_of(labels: dict[str, Any], owners: dict[str, dict[str, str]] | None = None) -> str:
    """The alert's `team` label; missing or empty: deterministic default from the owners map — the
    owning system's repo name for an app-owned workload, else `infra`. Never `domain` by default: an
    unlabelled alert is investigated here rather than dropped (an app's exported rules all carry a
    team; this covers a future rule that forgets it)."""
    team = str(labels.get("team") or "").strip()
    if team:
        return team
    owner = owner_of(labels, owners)
    return cfg.DEFAULT_TEAM if owner == cfg.DEFAULT_OWNER else owner


def incident_owner(labels: dict[str, Any], owners: dict[str, dict[str, str]] | None = None) -> str:
    """The system an incident is handed to: the team label when it names a system (an app's
    rules say team=<its repo>: the rule's author is the contract), else the owners map."""
    team = team_of(labels, owners)
    return team if team in systems(owners) else owner_of(labels, owners)


def handoff(alert: dict[str, Any], number: int, owner: str, post=None) -> bool:
    """Level-2 handoff: a structured post in #engineering for an incident another system owns."""
    if owner == cfg.DEFAULT_OWNER:
        return False
    name = re.sub(r"[^A-Za-z0-9_.:-]", "", str((alert.get("labels") or {}).get("alertname", "alert")))[:80]
    where = "on the issue" if cfg.GITHUB_ON else "in the incident post"
    text = (f":arrow_right: **Handoff to {owner}**: [incident] {name} — {github.issue_link(f'#{number}', number)} "
            f"(label `owner:{owner}`; HolmesGPT's investigation is {where})")
    return paging.chat_post(text, channel=cfg.ENGINEERING_CHANNEL, post=post,
                     props={"handoff_owner": owner, "handoff_issue": str(number), "handoff_status": "open"})


def notify_incident(alert: dict[str, Any], number: int, run: dict[str, Any], post=None,
                    root_id: str = "") -> bool:
    labels = alert.get("labels") or {}
    name = re.sub(r"[^A-Za-z0-9_.:-]", "", str(labels.get("alertname", "alert")))[:80]
    grounded = "" if run.get("tools", 1) else " _(no tool calls: not grounded, check by hand)_"
    head = f":mag: **[incident] {name}** ({common.chat_safe(labels.get('severity', '?'), 20)}) — "
    if cfg.GITHUB_ON:
        text = (f"{head}{common.chat_safe(summary_of(run.get('result', '')), 400)}{grounded}\n"
                f"Investigation: {github.issue_link(f'#{number}', number)}")
    else:                                   # no issue to open: the investigation itself, in chat
        text = f"{head}local issue #{number}{grounded}\n\n{common.chat_safe(run.get('result', ''))}"
    if (run.get("pause_settled") or {}).get("state") == "posted":   # people reacted here instead of on the card
        text += (f"\n\n:warning: **HolmesGPT paused before a tool that needs approval.** Approve or deny the :warning: **Approval requested** "
                 f"card in ~{cfg.DECISIONS_CHANNEL}. Reactions on this post do nothing.")
    props = paging.bridge_props("incident", run)
    if root_id:
        return bool(paging.journey_post(text, root_id=root_id, props=props, post=post,
                                        channel=paging.journey_channel(labels.get("severity", ""))))
    return paging.chat_post(text, post=post, props=props)


def investigation_queue(state: dict[str, Any], present: dict[str, dict[str, Any]], now: dt.datetime) -> list[str]:
    return [fp for action, fp in plan(list(present.values()), state, common.today_et(now), now) if action == "investigate"]


def pending_investigation(stamp: str) -> dict[str, Any]:
    return {"state": "pending", "attempts": 0, "queued_at": stamp}


def incidents(gh: github.GitHub, *, dry_run: bool, state_path: Path, fetch=fetch_alerts, holmes=llm.run_holmes,
              now: dt.datetime | None = None, alerts: list[dict[str, Any]] | None = None,
              checkpoint: Callable[[], None] | None = None, max_runs: int | None = None,
              ready: Callable[[], bool] | None = None) -> list[tuple[str, str]]:
    """One pass: cheap GitHub steps (open, reopen, still firing, resolve; bounded), then at most
    max_runs HolmesGPT investigations from the queue. State is saved after every side effect, so an
    exception anywhere loses nothing already done and repeats nothing already posted. Returns the
    steps taken: [(open|reopen|still_firing|resolve|investigate, fingerprint)]."""
    current = (now or dt.datetime.now(dt.timezone.utc))
    state = store.load_state(state_path)
    day, stamp = common.today_et(current), common.iso_utc(current)
    present = {a["fingerprint"]: a for a in bridge_alerts(alerts if alerts is not None else fetch())}
    actions = plan(list(present.values()), state, day, current)
    taken: list[tuple[str, str]] = []

    def save() -> None:
        if not dry_run:
            store.save_state(state_path, state)

    steps = 0
    for action, fp in actions:
        if action == "investigate":
            continue
        taken.append((action, fp))
        rec = state["alerts"].get(fp) or {}
        common.log(f"{action} {fp} {rec.get('alertname') or (present.get(fp) or {}).get('labels', {}).get('alertname')}")
        if dry_run:
            continue
        if steps >= cfg.MAX_GITHUB_STEPS_PER_TICK:
            common.log(f"GitHub step budget ({cfg.MAX_GITHUB_STEPS_PER_TICK}) used; the rest wait for the next tick")
            taken.pop()
            break
        steps += 1
        if action == "open":
            alert = present[fp]
            labels = alert.get("labels") or {}
            owner = incident_owner(labels)
            number = gh.find_issue(github.marker(fp))
            if number is None:
                number = gh.create_issue(github.issue_title(alert), github.issue_body(alert),
                                         ["incident", f"severity:{labels.get('severity')}", f"owner:{owner}"])
            else:
                gh.reopen(number)                   # state was lost (moved aside): the issue may be closed
            state["alerts"][fp] = {"issue": number, "status": "firing", "last_day": day, "owner": owner,
                                   "alertname": labels.get("alertname"), "opened_at": stamp,
                                   "investigation": pending_investigation(stamp)}
            save()
        elif action == "reopen":
            gh.reopen(rec["issue"])
            last = common.parse_time((rec.get("investigation") or {}).get("last_run_at"))
            cooling = last is not None and current - last < dt.timedelta(hours=cfg.REINVESTIGATE_COOLDOWN_HOURS)
            for k in ("resolved_at", "closed", "resolve_commented"):
                rec.pop(k, None)
            rec.update(status="firing", last_day=day, refired_at=stamp)
            if not cooling:
                rec["investigation"] = pending_investigation(stamp)
            save()
            gh.comment(rec["issue"], f"Fired again {stamp}; issue reopened. " + (
                f"Last investigated {last.isoformat(timespec='seconds')}: not re-investigated within "
                f"{cfg.REINVESTIGATE_COOLDOWN_HOURS} h." if cooling else "HolmesGPT investigates again."))
        elif action == "still_firing":
            gh.comment(rec["issue"], f"Still firing on {day} (ET); not re-investigated.")
            rec["last_day"] = day
            save()
        elif action == "resolve":                   # close, then comment: each once, resumable
            if not rec.get("closed"):
                rec["status"] = "resolving"
                gh.close(rec["issue"])
                rec["closed"] = True
                save()
            if not rec.get("resolve_commented"):
                gh.comment(rec["issue"], f"Resolved {stamp} (no longer in Alertmanager).")
                rec["resolve_commented"] = True
                save()
            rec.update(status="resolved", resolved_at=stamp)
            save()

    runs, limit = 0, cfg.MAX_RUNS_PER_TICK if max_runs is None else max_runs
    queue = investigation_queue(state, present, current)
    # 1. pick this tick's investigations, in queue order (critical first), and record each as started
    chosen: list[str] = []
    for i, fp in enumerate(queue):
        rec = state["alerts"][fp]
        inv = rec.setdefault("investigation", pending_investigation(stamp))
        alert = present[fp]
        if dry_run:
            common.log(f"investigate {fp} {alert['labels'].get('alertname')} (dry run)")
            taken.append(("investigate", fp))
            continue
        used = int(state["investigations"].get(day, 0))
        if used >= cfg.DAILY_CAP:                       # issues stay open; the queue waits for budget
            telemetry.METRICS.cap_reached = 1
            common.log(f"daily cap {cfg.DAILY_CAP} reached; {len(queue) - i} investigation(s) wait")
            for waiting in queue[i:]:
                w = state["alerts"][waiting]
                if (w.get("investigation") or {}).get("cap_noted") != day and steps < cfg.MAX_GITHUB_STEPS_PER_TICK:
                    steps += 1
                    gh.comment(w["issue"], f"Not investigated yet: today's HolmesGPT cap ({cfg.DAILY_CAP}) is used up. "
                                           "It is investigated when budget is available (next ET day at the latest).")
                    w.setdefault("investigation", pending_investigation(stamp))["cap_noted"] = day
                    save()
            break
        if runs >= limit:
            common.log(f"{len(queue) - i} investigation(s) wait for the next tick (at most {limit} per tick)")
            break
        if not chosen and ready and not ready():    # HolmesGPT not up yet: no attempt spent
            common.log(f"{len(queue) - i} investigation(s) wait: HolmesGPT is not healthy yet")
            break
        inv.update(state="running", attempts=int(inv.get("attempts") or 0) + 1, last_run_at=stamp)
        inv.pop("next_at", None)
        state["investigations"][day] = used + 1
        save()
        common.log(f"investigate {fp} {alert['labels'].get('alertname')} (attempt {inv['attempts']})")
        labels = alert.get("labels") or {}
        opened = paging.journey_post(
            f":hourglass_flowing_sand: **Investigating** `{common.chat_safe(labels.get('alertname'), 80)}` "
            f"({common.chat_safe(labels.get('severity') or 'warning', 20)}). Reading workload state, logs and "
            f"metrics. Nothing is changed. A write, if HolmesGPT asks for one, is posted for approval in "
            f"~{cfg.DECISIONS_CHANNEL}.", channel=paging.journey_channel(labels.get("severity") or "warning"))
        if opened:
            inv["journey_post_id"] = opened
            save()
        taken.append(("investigate", fp))
        chosen.append(fp)
        runs += 1
    if not chosen:
        if not dry_run:
            store.prune_state(state, current)
            save()
        telemetry.METRICS.cap_reached = int(state["investigations"].get(day, 0) >= cfg.DAILY_CAP)
        return taken
    if checkpoint:
        checkpoint()                                # heartbeat + critical relay before the slow runs

    # 2. the slow part, in parallel (settings.max_parallel_investigations): only the HolmesGPT calls; state, chat
    #    and issues are touched in step 3, in this thread, in queue order
    def investigate(fp: str) -> tuple[str, str, dict[str, Any]]:
        prompt = pr.incident_prompt(present[fp])
        try:
            run = (llm.run_holmes_streaming(prompt, present[fp]) if holmes is llm.run_holmes and cfg.approvals_on()
                   else holmes(prompt))
        except Exception as exc:  # noqa: BLE001 — one failed run never stops the others
            run = {"result": f"_HolmesGPT failed ({type(exc).__name__})._", "error": True, "ok": False, "tools": 0}
        return fp, prompt, run
    width = max(1, min(cfg.MAX_PARALLEL_INVESTIGATIONS, len(chosen)))
    if width == 1:
        results = [investigate(fp) for fp in chosen]
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=width, thread_name_prefix="investigate") as pool:
            results = list(pool.map(investigate, chosen))

    # 3. apply each result, in queue order
    for fp, prompt, run in results:
        rec = state["alerts"][fp]
        inv = rec["investigation"]
        alert = present[fp]
        if run.get("pause"):
            try:
                settled = pause_card.settle(run["pause"])
            except (OSError, TimeoutError, ValueError) as exc:
                common.log(f"holmes pause was not posted: {type(exc).__name__}")
                settled = {"state": "error", "detail": type(exc).__name__}
            run["pause_settled"] = settled
            if settled.get("state") == "refused" and settled.get("answer"):
                run["result"] = settled["answer"]
        telemetry.METRICS.investigation("incident", run)
        run["record_path"] = store.record_rel(store.record("incident", f"{alert['labels'].get('alertname')}-{fp}", prompt, run))
        if run.get("error"):
            paging.journey_post(f"The investigation did not finish ({common.chat_safe(run.get('result', ''), 500)}).",
                                root_id=str(inv.get("journey_post_id") or ""),
                                channel=paging.journey_channel((alert.get("labels") or {}).get("severity") or "warning"))
            if inv["attempts"] >= cfg.INVESTIGATION_ATTEMPTS:
                inv["state"] = "failed"
                save()
                gh.comment(rec["issue"], f"HolmesGPT failed {inv['attempts']} times on this alert "
                                         f"({run['result']}); investigate by hand.{pr.footer(run)}")
            else:
                inv.update(state="retry", next_at=common.iso_utc(current + dt.timedelta(minutes=cfg.RETRY_MINUTES * inv["attempts"])))
                save()
                common.log(f"investigation of {fp} failed; retry after {inv['next_at']}")
            continue
        gh.comment(rec["issue"], run["result"] + pr.footer(run))
        inv.update(state="done", done_at=stamp)
        save()
        notify_incident(alert, rec["issue"], run, root_id=str(inv.get("journey_post_id") or ""))
        if not rec.get("handed_off"):
            if handoff(alert, rec["issue"], rec.get("owner") or incident_owner(alert.get("labels") or {})):
                rec["handed_off"] = True
                save()
    if not dry_run:
        store.prune_state(state, current)
        save()
    telemetry.METRICS.cap_reached = int(state["investigations"].get(day, 0) >= cfg.DAILY_CAP)
    return taken
