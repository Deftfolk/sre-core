"""Health checks on the rolling [health] issue (slots marked before the run, capped, retried once)
and the weekday decisions-channel digest (deterministic, no LLM)."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Callable

from .. import prompting as pr

from . import common, github, llm, paging, store, telemetry
from . import config as cfg


class _Acts:
    """The product's actions (pack catalog), read when used: tests and the bridge set cfg.CARDS once."""

    def __getattr__(self, name):
        return getattr(cfg.cards(), name)


acts = _Acts()

DIGEST_SLOT = (9, 0)                                   # ET weekdays, after the 08:45 pre-open health check


def verdict_of(answer: str) -> str:
    found = re.findall(r"\b(HEALTHY|DEGRADED|DOWN)\b", answer or "")
    return found[-1] if found else "UNKNOWN"


def notify_health(when: str, title: str, number: int, run: dict[str, Any], post=None) -> bool:
    verdict = verdict_of(run.get("result", ""))
    icon = {"HEALTHY": ":white_check_mark:", "DEGRADED": ":warning:", "DOWN": ":red_circle:"}.get(verdict, ":grey_question:")
    return paging.chat_post(f"{icon} **{when} health check: {verdict}** — {github.issue_link(title, number)}", post=post,
                     props=paging.bridge_props("health", run))


class HealthRunFailed(RuntimeError):
    """HolmesGPT gave no health answer (the slot may be retried)."""


HEALTH_PREFIX = "[health] "


def health_check(gh: github.GitHub, when: str, *, dry_run: bool, holmes=llm.run_holmes, now: dt.datetime | None = None,
                 post_failure: bool = True) -> str:
    """One health check on the rolling issue "[health] <ET day>". Creating a day's issue closes every
    other open [health] issue (Friday's on Monday too). A failed run raises HealthRunFailed unless
    post_failure (the last attempt), which posts the failure so a human looks."""
    current = now or dt.datetime.now(common.ET)
    if when == "auto":
        when = "pre-open" if current.astimezone(common.ET).hour < 12 else "post-close"
    day = common.today_et(current)
    title = f"{HEALTH_PREFIX}{day}"
    prompt = pr.health_prompt(when)
    run = holmes(prompt, 30)
    telemetry.METRICS.investigation("health", run)
    if not dry_run:
        run["record_path"] = store.record_rel(store.record("health", when, prompt, run, now=current))
    if run.get("error") and not post_failure:
        raise HealthRunFailed(run.get("result", ""))
    body = f"**{when} health check**\n\n{run['result']}{pr.footer(run)}"
    if dry_run:
        print(body)
        return title
    number = gh.find_issue_by_title(title)
    if number is None:
        number = gh.create_issue(title, f"Rolling daily health issue for {day} (ET). HolmesGPT comments "
                                        "a pre-open and a post-close check.", ["health"])
    for other, other_title in gh.open_issues_titled(HEALTH_PREFIX):
        if other != number and other_title != title:
            gh.close(other)
    gh.comment(number, body)
    notify_health(when, title, number, run)
    return title


def health_slots(state: dict[str, Any], day: str) -> dict[str, dict[str, Any]]:
    raw = (state.get("health") or {}).get(day)
    if isinstance(raw, list):                       # before 2026-12-20: a list of slots run
        return {s: {"done": True, "attempts": 1} for s in raw}
    return raw if isinstance(raw, dict) else {}


def due_health_slots(state: dict[str, Any], now: dt.datetime) -> list[str]:
    """Health-check slots due now: weekdays, at or after the slot time, not done, fewer than
    HEALTH_ATTEMPTS runs, and RETRY_MINUTES since a failed one."""
    et = now.astimezone(common.ET)
    if et.weekday() >= 5:
        return []
    slots = health_slots(state, et.date().isoformat())
    out = []
    for name, (h, m) in cfg.HEALTH_SLOTS.items():
        s = slots.get(name) or {}
        last = common.parse_time(s.get("last"))
        if (et.hour, et.minute) >= (h, m) and not s.get("done") and int(s.get("attempts") or 0) < cfg.HEALTH_ATTEMPTS \
                and (last is None or now - last >= dt.timedelta(minutes=cfg.RETRY_MINUTES)):
            out.append(name)
    return out


def run_health_slots(gh: github.GitHub, state_path: Path, current: dt.datetime, holmes=llm.run_holmes,
                     checkpoint: Callable[[], None] | None = None, ready: Callable[[], bool] | None = None) -> list[str]:
    """Due slots: marked (attempt counted, against the daily cap too) BEFORE the run, so a failing
    check is retried at most HEALTH_ATTEMPTS times instead of every tick."""
    done = []
    for slot in due_health_slots(store.load_state(state_path), current):
        state = store.load_state(state_path)
        day = current.astimezone(common.ET).date().isoformat()
        if int(state["investigations"].get(day, 0)) >= cfg.DAILY_CAP:
            common.log(f"health check {slot} skipped: daily cap {cfg.DAILY_CAP} reached")
            telemetry.METRICS.cap_reached = 1
            break
        if ready and not ready():                       # HolmesGPT not up yet: the slot is not spent
            common.log(f"health check {slot} waits: HolmesGPT is not healthy yet")
            break
        slots = health_slots(state, day)
        s = slots.setdefault(slot, {})
        s.update(attempts=int(s.get("attempts") or 0) + 1, last=common.iso_utc(current))
        state["health"] = {d: v for d, v in (state.get("health") or {}).items() if d >= day} | {day: slots}
        state["investigations"][day] = int(state["investigations"].get(day, 0)) + 1
        store.save_state(state_path, state)
        if checkpoint:
            checkpoint()
        try:
            title = health_check(gh, slot, dry_run=False, holmes=holmes, now=current,
                                 post_failure=s["attempts"] >= cfg.HEALTH_ATTEMPTS)
        except HealthRunFailed:
            common.log(f"health check {slot} failed (attempt {s['attempts']}/{cfg.HEALTH_ATTEMPTS})")
            continue
        state = store.load_state(state_path)
        slots = health_slots(state, day)
        slots.setdefault(slot, {})["done"] = True
        state["health"] = (state.get("health") or {}) | {day: slots}
        store.save_state(state_path, state)
        common.log(f"health check {title} ({slot})")
        done.append(slot)
    return done


def digest_due(state: dict[str, Any], now: dt.datetime) -> bool:
    et = now.astimezone(common.ET)
    return et.weekday() < 5 and (et.hour, et.minute) >= DIGEST_SLOT and state.get("digest") != et.date().isoformat()


def build_digest(state: dict[str, Any], data_dir: Path, now: dt.datetime) -> str:
    """The daily decisions-channel digest: deterministic (no LLM), links only, nothing a person must
    parse twice. Firing incidents, approvals waiting, the latest health verdict, yesterday's work."""
    firing = sorted((r.get("alertname") or "?", r.get("issue")) for r in (state.get("alerts") or {}).values()
                    if r.get("status") == "firing")
    try:
        props = json.loads((data_dir / cfg.ACTIONS_STATE).read_text()).get("proposals") or {}
    except (OSError, ValueError):
        props = {}
    waiting = [r["proposal"] for r in props.values() if isinstance(r, dict) and isinstance(r.get("proposal"), dict)
               and r.get("post_id") and not r.get("bridge_decision") and not r.get("outcome")
               and not acts_expired(r["proposal"], now)]
    since = (now.astimezone(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat(timespec="seconds")
    kinds: dict[str, int] = {}
    verdict, base = "no health check yet today", data_dir / "investigations"
    for day in sorted(base.iterdir())[-2:] if base.is_dir() else []:
        for f in sorted(day.glob("*.json")):
            try:
                rec = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if str(rec.get("at") or "") >= since:
                kinds[rec.get("kind", "?")] = kinds.get(rec.get("kind", "?"), 0) + 1
                if rec.get("kind") == "health":
                    verdict = f"{verdict_of(str(rec.get('answer') or ''))} ({rec.get('key')})"
    day = now.astimezone(common.ET).date().isoformat()
    lines = [f":clipboard: **Daily digest {day}**"]
    lines.append(f"- **Firing incidents:** {len(firing)}" + "".join(
        f"\n  - {common.chat_safe(n, 80)} — {github.issue_link(f'#{i}', i)}" for n, i in firing[:10]))
    lines.append(f"- **Approvals waiting:** {len(waiting)}" + "".join(
        f"\n  - {acts_describe(p)} · expires {p.get('expires_at')}" for p in waiting[:10]))
    try:
        chat = json.loads((data_dir / cfg.CHAT_STATE).read_text())
    except (OSError, ValueError):
        chat = {}
    paged, acks = chat.get("paged") or {}, chat.get("acks") or {}
    unacked = sorted(str(r.get("alertname")) for fp, r in paged.items() if fp not in acks)
    lines.append(f"- **Critical pages open:** {len(paged)}, unacknowledged {len(unacked)}"
                 + (f" ({', '.join(common.chat_safe(n, 60) for n in unacked[:5])}); react ✅ in #{cfg.CRITICAL_CHANNEL}"
                    if unacked else ""))
    lines.append(f"- **Health:** {verdict}")
    lines.append(f"- **Paging:** {paging_line()}")
    lines.append("- **Last 24 h:** " + (", ".join(f"{v} {k}" for k, v in sorted(kinds.items())) or "no investigations"))
    return "\n".join(lines)


def paging_line() -> str:
    """The recorded paging decision (the product's paging mode), one line every weekday, so
    the accepted risk stays visible without an alert that fires forever."""
    if cfg.PAGING_MODE == "mac-only":
        return "Mac only (no phone pages, no dead-man switch)"
    return "off-host (phone pages + dead-man switch; OffHostPagingNotConfigured fires while either is missing)"


def acts_expired(p: dict[str, Any], now: dt.datetime) -> bool:
    try:
        return acts.expired(p, now)
    except Exception:  # noqa: BLE001 — unreadable = treat as expired (never shown as actionable)
        return True


def acts_describe(p: dict[str, Any]) -> str:
    try:
        return acts.describe(p)
    except Exception:  # noqa: BLE001
        return f"`{common.chat_safe(str(p.get('action')), 40)}`"


def post_digest(state_path: Path, current: dt.datetime) -> None:
    state = store.load_state(state_path)
    if cfg.MM_WEBHOOK and cfg.DIGEST and digest_due(state, current):
        if paging.chat_post(build_digest(state, state_path.parent, current), channel=cfg.DECISIONS_CHANNEL):
            state = store.load_state(state_path)
            state["digest"] = current.astimezone(common.ET).date().isoformat()
            store.save_state(state_path, state)
            common.log("digest posted to #" + cfg.DECISIONS_CHANNEL)
