"""The Temporal orchestration backbone (docs/BUILD-VS-ADOPT.md sections 4 and 7; issues #42-#47).

The only package in sre_core that may import the pinned `temporalio` SDK (AGENTS.md). Workflows here are
deterministic orchestration only: every check and every side effect is an activity that calls the standard-library
core (runner, cards, guards, executors), so the approval check, signing and guards are the same code today's
actuator runs. A Temporal message (an Update or Signal) is never an approval: it only wakes a workflow, which then
re-reads the decision from the chat server in an activity (invariant 1).

- action.py      the Action workflow: card -> approval re-checked on the chat server -> guards -> run once ->
                 postcondition -> page
- activities.py  the activities, bound to one product's Runner
- worker.py      `python -m sre_core.flow.worker`: the worker plus the bridge-queue intake
"""

TASK_QUEUE_PREFIX = "sre-actuator-"


def task_queue(pack_id: str) -> str:
    """One task queue per product: its actuator activities run only on that product's worker."""
    return f"{TASK_QUEUE_PREFIX}{pack_id}"
