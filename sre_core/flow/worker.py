"""`python -m sre_core.flow.worker ...`: one product's Temporal worker for the Action workflow (issue #44).

It runs the Action workflow and its activities on the product's task queue (sre_core.flow.task_queue), one activity
at a time, and takes HolmesGPT's proposal requests from the bridge's queue: each starts one Action workflow whose ID
is the request's queue ID, so a request replayed after a crash never starts a second one (it is acked either way).
Until the Incident workflow (issue #45) starts Actions itself, this intake is the only way in.

The worker holds the signing key and the actuator's chat token, as the launchd actuator does; it replaces that job
for packs that run the flow. Temporal must be reachable only from the host (the pod binds it to loopback).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker

from .. import runner as runner_mod
from . import task_queue
from .action import Action
from .activities import ActuatorActivities

INTAKE_SECONDS = 30


async def start_actions(client: Client, queue: str, requests: list[dict], settings: dict) -> list[str]:
    """Start one Action per request (workflow ID = its queue ID); returns the queue IDs to ack. A request without a
    queue ID cannot be deduplicated and is skipped (the bridge always sets one). Only the proposal fields pass:
    the bridge cannot set workflow settings such as the action timeout."""
    done = []
    for req in requests:
        qid = str(req.get("queue_id") or "")
        if not qid:
            continue
        try:
            fields = {k: req[k] for k in ("action", "target", "reason", "alertname", "fingerprint", "queue_id") if k in req}
            await client.start_workflow(Action.run, {**fields, **settings}, id=f"action-{qid}", task_queue=queue,
                                        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
        except WorkflowAlreadyStartedError:
            pass                                    # a replay: that request already has its workflow
        done.append(qid)
    return done


async def intake(client: Client, queue: str, take, ack, settings: dict) -> None:
    loop = asyncio.get_running_loop()
    while True:
        try:
            requests = await loop.run_in_executor(None, take)
            done = await start_actions(client, queue, requests, settings)
            if done:
                await loop.run_in_executor(None, ack, done)
        except Exception as exc:  # noqa: BLE001 — the queue keeps the requests; try again next round
            print(f"intake: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        await asyncio.sleep(INTAKE_SECONDS)


async def main_async(args: argparse.Namespace) -> int:
    r = runner_mod.from_files(args.pack, args.secrets, args.state, args.mode, kill_switches=args.kill_switch)
    if r.pack["actions"]["signer"] != "actuator":
        print("the flow needs actions.signer: actuator", file=sys.stderr)
        return 2
    mm, post = runner_mod.chat(r, args.secrets, args.chat_url)
    take, ack = runner_mod.bridge_queue(r, args.bridge_container, args.bridge_script)
    client = await Client.connect(args.temporal, namespace=args.namespace)
    queue = task_queue(r.pack["id"])
    acts = ActuatorActivities(r, post, mm)
    settings = {"postcondition_minutes": r.limits.postcondition_minutes}
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = Worker(client, task_queue=queue, workflows=[Action], activities=acts.all(), activity_executor=pool,
                        max_concurrent_activities=1)
        await asyncio.gather(worker.run(), intake(client, queue, take, ack, settings))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sre_core.flow.worker")
    ap.add_argument("--pack", type=Path, required=True)
    ap.add_argument("--secrets", type=Path, required=True)
    ap.add_argument("--state", type=Path, required=True)
    ap.add_argument("--mode", choices=("dry-run", "execute"), default="dry-run")
    ap.add_argument("--bridge-container", required=True)
    ap.add_argument("--bridge-script", required=True)
    ap.add_argument("--chat-url", required=True)
    ap.add_argument("--temporal", default="127.0.0.1:7233", help="the Temporal frontend (host:port)")
    ap.add_argument("--namespace", default="sre")
    ap.add_argument("--kill-switch", type=Path, action="append")
    return asyncio.run(main_async(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
