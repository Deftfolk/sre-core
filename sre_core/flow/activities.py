"""The Action workflow's activities, bound to one product's Runner (sre_core.runner).

Each is a thin call into the standard-library core, so the approval check, signing, guards, executors and audit
entries are exactly today's actuator's. Synchronous (the core blocks on subprocesses and HTTP): the worker runs them
in a single thread, one at a time, which keeps the guards' read-check-act on the audit log serial, as the actuator's
run lock does today.

A delivery that did not land (no post id from the chat server) raises, so Temporal retries it; a check or an
executor never raises for a policy outcome, it returns it.
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from temporalio import activity
from temporalio.exceptions import ApplicationError

from .. import actuator as engine
from .. import cards
from .. import runner as runner_mod


class ActuatorActivities:
    def __init__(self, r: runner_mod.Runner, post: Callable[[str, str, dict], str], mm: Any) -> None:
        self.r, self.post, self.mm = r, post, mm
        r._mm = mm

    def all(self) -> list:
        return [self.propose, self.check, self.execute, self.outcome, self.record, self.page, self.still_firing,
                self.postcondition_failed]

    @activity.defn(name="propose")
    def propose(self, req: dict[str, Any]) -> dict[str, Any]:
        """One card per workflow: a retry after the card was posted returns that card instead of posting another."""
        rid = str(req.get("request_id") or "")
        for rec in self.r.records() if rid else []:
            if rec.get("event") == "proposed" and rec.get("request") == rid:
                return {"status": "posted", "proposal": rec["signed"], "post_id": str(rec.get("post_id") or "")}
        res = self.r.sign_and_post(req, self.post)
        if res["status"] == "unposted":
            raise ApplicationError("the card was not posted (no post id from the chat server)")
        return res

    @activity.defn(name="check")
    def check(self, pair: dict[str, Any]) -> dict[str, Any]:
        """The full execution-time check, the approval read from the chat server itself."""
        verdict, why, d = self.r.check(pair, self.r.cfg, self.r.key, self.r.io.now(), None, self.mm)
        return {"verdict": verdict, "why": why, "by": d.by if d else "",
                "at": cards.stamp(d.at) if d and d.at else ""}

    @activity.defn(name="execute")
    def execute(self, a: dict[str, Any]) -> dict[str, str]:
        """Runs only what the full check approves at this moment (Runner.run_if_approved): the workflow's input is
        not trusted, so a forged, replayed or reset request cannot cause an action."""
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["res"] = self.r.run_if_approved({"proposal": a["proposal"], "post_id": a.get("post_id", "")})
            except BaseException as exc:  # noqa: BLE001 — reported as the activity's failure
                box["exc"] = exc
        t = threading.Thread(target=run, daemon=True)
        t.start()
        while t.is_alive():                         # the playbook runs: tell Temporal this worker is alive
            t.join(timeout=20)
            if activity.in_activity():              # called directly (tests), there is no one to tell
                activity.heartbeat()
        if "exc" in box:
            raise box["exc"]
        status, detail = box["res"]
        return {"status": status, "detail": detail[:engine.MAX_OUTPUT]}

    @activity.defn(name="outcome")
    def outcome(self, a: dict[str, Any]) -> None:
        if not self.post(runner_mod.outcome_text(a["id"], a["status"], a["detail"]), a["post_id"], {}):
            raise ApplicationError("the outcome was not posted")

    @activity.defn(name="record")
    def record(self, a: dict[str, Any]) -> None:
        engine.audit(self.r.state_dir, a["event"], a["proposal"], a.get("detail", ""), at=self.r.io.now())

    @activity.defn(name="page")
    def page(self, a: dict[str, Any]) -> None:
        if not self.post(a["text"], a.get("post_id", ""), {}):
            raise ApplicationError("the page was not posted")

    @activity.defn(name="still_firing")
    def still_firing(self, p: dict[str, Any]) -> bool:
        firing = self.r.still_firing(p)
        if firing is None:
            raise ApplicationError("Alertmanager cannot be read")
        return firing

    @activity.defn(name="postcondition_failed")
    def postcondition_failed(self, p: dict[str, Any]) -> str:
        return self.r.postcondition_failed(p, self.r.io.now())
