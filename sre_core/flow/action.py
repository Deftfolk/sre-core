"""The Action workflow (issue #44): one proposal from request to outcome, durably.

    propose (sign, post the card)  ->  until approved, refused or expired: check (the approval re-read from the chat
    server, the kill switch, catalog, breaker, rate limits, Alertmanager confirmation, product gates)  ->  execute
    once  ->  outcome in the card's thread  ->  for an alert-triggered action: wait out the postcondition window,
    then page approvers if the alert still fires

It replaces the actuator's cycle loop, state.json/open.json, the outbox and the queue bookkeeping; the checks
themselves are the core's (activities.py). Deterministic: no I/O, no clock but workflow.now(), activities by name.

- `wake` (Update) only makes the workflow re-check now instead of at its next poll. It carries no decision and
  is accepted from anyone: the decision is always read from the chat server (AGENTS.md, invariant 1).
- execute runs with maximum_attempts=1. An attempt that times out or whose worker dies is `interrupted`, recorded
  and posted, never retried (at most once).
- The workflow enforces the card's lifetime itself too: past it, the card is `expired`, whatever the chat says.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

POLL = timedelta(seconds=30)                    # how often an open card is re-checked without a wake
CARD_LIFETIME = timedelta(minutes=31)           # the 30-minute card TTL plus a minute of clock skew
ACTION_TIMEOUT = timedelta(minutes=100)         # longer than an executor allows itself (--check 30 + run 60 min)
HEARTBEAT = timedelta(minutes=2)                # a lost worker is noticed this fast while a playbook runs
POSTCONDITION = timedelta(minutes=10)           # CONTRACT.md section 3.6

READ = {"start_to_close_timeout": timedelta(minutes=2),
        "retry_policy": RetryPolicy(initial_interval=timedelta(seconds=5), maximum_attempts=5)}
DELIVER = {"start_to_close_timeout": timedelta(minutes=2),        # posting to chat: keep trying for about an hour
           "retry_policy": RetryPolicy(initial_interval=timedelta(seconds=10), backoff_coefficient=2.0,
                                       maximum_interval=timedelta(minutes=5), maximum_attempts=20)}
ONCE = RetryPolicy(maximum_attempts=1)

INTERRUPTED = ("the actuator stopped mid-action (its worker was lost or the run timed out); check the stack by hand. "
               "Nothing is retried.")


@workflow.defn(name="Action")
class Action:
    def __init__(self) -> None:
        self._wake = False
        self._stage = "new"
        self._why = ""

    @workflow.run
    async def run(self, req: dict[str, Any]) -> dict[str, Any]:
        timeout = timedelta(seconds=int(req.get("action_timeout_s") or ACTION_TIMEOUT.total_seconds()))
        settle = timedelta(minutes=float(req.get("postcondition_minutes") or POSTCONDITION.total_seconds() / 60))

        posted = await workflow.execute_activity("propose", {**req, "request_id": workflow.info().workflow_id}, **DELIVER)
        if posted["status"] != "posted":
            return self._end("refused", posted.get("why", ""))
        p, card = posted["proposal"], posted["post_id"]
        pair = {"proposal": p, "post_id": card}
        deadline = workflow.now() + CARD_LIFETIME

        self._stage = "awaiting-approval"
        res: dict[str, str] = {}
        while True:
            v = await workflow.execute_activity("check", pair, **READ)
            if v["verdict"] == "execute":
                self._stage = "executing"
                try:
                    res = await workflow.execute_activity(
                        "execute", {"proposal": p, "post_id": card}, start_to_close_timeout=timeout,
                        heartbeat_timeout=HEARTBEAT, retry_policy=ONCE)
                except ActivityError:
                    res = {"status": "interrupted", "detail": INTERRUPTED}
                    await workflow.execute_activity("record", {"event": "interrupted", "proposal": p,
                                                               "detail": INTERRUPTED}, **READ)
                if res["status"] != "wait":         # the gates closed again between check and execute: keep waiting
                    break
                v = {"verdict": "wait", "why": res["detail"]}
                self._stage = "awaiting-approval"
            if v["verdict"] == "refuse" or workflow.now() >= deadline:
                why = v["why"] if v["verdict"] == "refuse" else "the card expired without an approval"
                detail = f"refused at execution time: {why}"
                await workflow.execute_activity("record", {"event": "refused", "proposal": p, "detail": detail}, **READ)
                await workflow.execute_activity("outcome", {"id": p["id"], "post_id": card, "status": "refused",
                                                            "detail": detail}, **DELIVER)
                return self._end("refused", why)
            self._why = v["why"]
            self._wake = False
            try:
                await workflow.wait_condition(lambda: self._wake, timeout=min(POLL, deadline - workflow.now()))
            except asyncio.TimeoutError:
                pass

        status, detail = res["status"], res["detail"]
        try:
            await workflow.execute_activity("outcome", {"id": p["id"], "post_id": card, "status": status,
                                                        "detail": detail}, **DELIVER)
        except ActivityError:                       # chat unreachable for about an hour: the audit log keeps the result
            await workflow.execute_activity("record", {"event": "outcome-undelivered", "proposal": p,
                                                       "detail": f"{status}: the outcome could not be posted"}, **READ)
        if status == "interrupted":
            await workflow.execute_activity("page", {"post_id": card, "text": (
                f"@channel :rotating_light: **Action interrupted** (`{p['id']}`): {INTERRUPTED}")}, **DELIVER)
        if status != "executed" or (p.get("trigger") or {}).get("kind") != "alert":
            return self._end(status, detail)

        self._stage = "postcondition"
        await workflow.sleep(settle)
        try:
            firing = await workflow.execute_activity("still_firing", p, **DELIVER)
        except ActivityError:                       # Alertmanager unreadable for about an hour: say so, loudly
            await workflow.execute_activity("page", {"post_id": card, "text": (
                f"@channel :warning: **Postcondition unknown** (`{p['id']}`): Alertmanager could not be read after "
                "the action; check the stack by hand.")}, **DELIVER)
            return self._end("executed", f"{detail}\npostcondition unknown: Alertmanager unreadable")
        if not firing:
            await workflow.execute_activity("record", {"event": "postcondition-ok", "proposal": p,
                                                       "detail": "the alert resolved"}, **READ)
            return self._end("executed", detail)
        text = await workflow.execute_activity("postcondition_failed", p, **READ)
        await workflow.execute_activity("page", {"post_id": card, "text": text}, **DELIVER)
        return self._end("failed", "postcondition failed: the triggering alert is still firing")

    def _end(self, status: str, why: str) -> dict[str, Any]:
        self._stage = status
        return {"status": status, "why": why}

    @workflow.update
    def wake(self) -> str:
        """Re-check now. Not an approval: the decision is read from the chat server."""
        self._wake = True
        return "re-checking against the chat server"

    @workflow.query
    def stage(self) -> dict[str, str]:
        return {"stage": self._stage, "why": self._why}
