> Research note, 2026-12-24. Written from a direct reading of the Temporal docs (pages linked inline), after the owner
> asked for a deeper look. **This supersedes the recommendation in `06-temporal.md`.** That note asked only what
> Temporal would replace in the remediation path, and so it missed most of the value.

# Temporal, read in depth: where it fits in sre-core

## What 06 missed

Note 06 measured Temporal against roughly 1,800 lines of the remediation path, and concluded "adopt later". But most of
sre-core's custom *infrastructure* code sits in the bridge and in the actuator's state handling, and that is exactly
what durable execution replaces:

| sre-core plumbing today | Where it lives | Temporal primitive |
|---|---|---|
| Polling tick loops: bridge every 120 s, actuator every 60 s via launchd | `bridge/main.py`, `actuator.plist.j2` | [Schedules](https://docs.temporal.io/schedule): overlap policies, pause, trigger, backfill, pause-on-failure |
| State files rewritten whole (`state.json`, `open.json`, `guards.json`, the outbox) | `bridge/lib/store.py`, `runner.py`, `actuator.py` | Workflow state persisted in Event History (Postgres) |
| One incident per alert fingerprint, plus dedup | `bridge/lib/incident.py` | Workflow ID = fingerprint; only one *open* execution per ID; conflict policy `USE_EXISTING` |
| Retries with backoff, 3 attempts, 6 h re-investigate cooldown | `bridge/lib/config.py`, `incident.py` | Activity retry policies; durable timers |
| `started` before acting; detecting `interrupted` after a crash | `actuator.py:436-475` | ActivityTaskScheduled/Started events; `maximum_attempts=1`; a timed-out attempt is never retried |
| A file-based proposal queue that loses requests on a crash (D3) | `proposals.py:189-213` | The proposal is workflow state (or a [Standalone Activity](https://docs.temporal.io/standalone-activity) job, persisted "before any Worker sees it") |
| Stuck-outcome detection (outbox refused for 15 min) | `actuator.py:498` | Activity retries plus visibility; a failed delivery is a visible failed activity |
| Run lock (`flock`), one cycle at a time | `actuator.py` `run_lock` | Workflow ID uniqueness; one entity workflow per target serialises its actions |
| Rate limits, loop breaker, per-target concurrency | `guards.py`, `guards.json` | [Entity Workflow](https://docs.temporal.io/design-patterns/entity-workflow) per action and target. "All operations on an entity go through a single Workflow, eliminating race conditions." Counts carried through Continue-As-New. |
| Approval expiry, timeout = deny, escalation | `cards.py`, `runner.py` | [Approval pattern](https://docs.temporal.io/design-patterns/approval): `wait_condition(..., timeout=)`; escalate on timeout, then auto-reject |
| Undo (R1.2, missing) | — | [Saga](https://docs.temporal.io/design-patterns/saga-pattern) compensations |
| Paging on guard trips and failed postconditions (R1.4, missing) | — | Timer branches and failure handlers in the workflow |
| Health-check slots: marked, capped, retried | `bridge/lib/health.py` | Schedules plus activities |
| Database, HA and restart survival (R4.4) | files on one Mac | Temporal persistence (Postgres); workers are stateless and restartable |
| An incident and action console (R4.10) | none | Temporal Web UI with OIDC SSO, custom search attributes (alertname, target, status), Queries for live state |

In short, Temporal doesn't replace the *product logic*: what to investigate, which action, the approval rules. It
replaces the hand-built machinery that keeps that logic durable. That machinery is the part that has bugs today (D1–D4
in the roadmap).

## Findings by page

- **AI agents ([Durable AI](https://docs.temporal.io/ai)):** the agent loop is a Workflow, and each model or tool call
  is an Activity, "so a crash resumes instead of restarting". Integrations include the Claude Agent SDK, OpenAI
  Agents SDK, Pydantic AI, LangGraph and Google ADK. There is a LiteLLM recipe.
- **Human in the loop ([cookbook](https://docs.temporal.io/ai/cookbook/human-in-the-loop-python)):**
  - The LLM proposes an action. A risky action waits for a person; the decision is delivered by Signal and matched
    to the pending `request_id`.
  - Timeout completes the workflow with a timeout result. Waiting "can last hours, days or indefinitely" with no
    compute.
  - Signals "may be duplicated in rare cases" ([approval](https://docs.temporal.io/design-patterns/approval)), so use
    idempotency keys. An **Update with a validator** gives the approver synchronous accept or reject, and is written
    to history only once accepted ([message passing](https://docs.temporal.io/encyclopedia/workflow-message-passing)).
- **Agent gateway ([Nexus](https://docs.temporal.io/ai/featured/agent-gateway-nexus), sample
  `temporal-community/temporal-ai-nexus-agent-gateway`):**
  - An MCP server in front of all tools. Each tool call becomes an Update on a per-session workflow, which validates
    the arguments against the tool's contract and applies policy: refuse, run, hold for a person, or run a gate tool
    first.
  - Typing "Approved" into the chat changes nothing; only the console decision does.
  - **This maps onto HolmesGPT directly,** because HolmesGPT consumes MCP servers. Read tools pass through, and
    write tools are held for approval. It's an alternative to `frontend_tools` pause mode.
  - **Caveats from the page:** identities travel unsigned in Nexus headers in the demo; it was tested only on the
    dev server; and "Temporal doesn't make side effects run once", so every side effect carries an idempotency key.
- **Who approved ([Principal Attribution](https://docs.temporal.io/principal-attribution)):**
  - The server records the authenticated caller on events (start, Signal, cancel; Updates aren't mentioned).
  - It is off by default for workflows (`frontend.enablePrincipalPropagation`, v1.31+) and in Public Preview on
    Cloud.
  - The client-supplied `identity` field "isn't suitable for an audit record".
  - It is "an audit record, not authorization". If a side effect depends on a user still being authorized, check
    that in the Activity.
- **Security ([self-hosted](https://docs.temporal.io/self-hosted-guide/security)):**
  - The default `noopAuthorizer` "allows **every** API request". An Authorizer and ClaimMapper (default JWT/JWKS,
    with per-namespace read/write/worker/admin roles) are mandatory.
  - mTLS for internode traffic and the frontend.
  - Web UI SSO through `TEMPORAL_AUTH_*`.
  - Payload codecs and a codec server for PII.
- **Footprint ([small deployment](https://docs.temporal.io/self-hosted-guide/small-deployment),
  [deployment](https://docs.temporal.io/self-hosted-guide/deployment)):**
  - A documented small setup is **one `temporal` container running all four services in one process, plus
    PostgreSQL for persistence and visibility, plus the Web UI**. No Elasticsearch.
  - Set `NUM_HISTORY_SHARDS` (e.g. 512) before the first start, since it can't change later.
  - SQLite (and `start-dev`, even with `--db-filename`) is for development and testing only.
  - There's no paid support for self-hosting.
  - Inference: this fits sre-core's single-host Podman pod as two more containers.
- **Background jobs ([Standalone Activity](https://docs.temporal.io/standalone-activity)):** GA. A durable job queue
  with Activity-ID deduplication (conflict policy Fail or Use Existing; reuse policies). `maximum_attempts=1` gives
  at-most-once. It needs Server v1.32+.
- **Operations ([use cases](https://docs.temporal.io/evaluate/use-cases-design-patterns)):** "Repeatable internal
  automation: provisioning, deployments, and scheduled maintenance" (Datadog infrastructure services, Netflix CI/CD),
  with Schedules, Polling and worker-specific task queues. AI SRE vendors Sherlocks AI and Traversal run on Temporal
  (`06-temporal.md`). Red Hat's AAP automation orchestrator ships a Temporal server image.

## How it would look in sre-core (sketch)

- **`Incident` workflow** (ID `incident-<fingerprint>`, started by the Alertmanager webhook receiver with
  `USE_EXISTING`):
  - Investigate: an activity streams HolmesGPT `/api/chat` and heartbeats per chunk.
  - Post findings: a Mattermost post, or a Playbooks run.
  - If HolmesGPT proposes an action, start a child `Action` workflow.
  - Cooldown timer; end on the resolved webhook or after a timeout.
- **`Action` workflow:**
  1. Post the signed card (activity).
  2. Wait for a decision Update, which the Mattermost reaction listener sends. A validator rejects a second decision
     or a non-approver. The wait times out at 30 min, which means expired.
  3. **Then an activity re-reads the reactions from the Mattermost server** (invariant 1: the decision comes from the
     chat server, never from a relay; deny wins).
  4. Ask the `Target` entity for a permit (rate limit, loop breaker, one at a time).
  5. Run `ansible-playbook --check --diff`, then confirm the alert is still firing.
  6. Run `ansible-playbook` with `maximum_attempts=1`.
  7. Poll the postcondition. On failure, page, and optionally run the undo as a saga compensation.
- **`Target` entity workflow** (ID `target-<action>-<target>`): the rate-limit window, loop-breaker state, a reset
  Update for the owner only, and Continue-As-New.
- **Schedules:** health checks, proactive sweeps, a graduation report.
- **Kill switch:** pause the Schedules, and have every `Action` check the switch in an activity right before
  executing (D1).

**What stays custom:** the workflow and activity code (the product logic), the webhook receiver and the Mattermost
reaction listener. Both shrink, because they only start workflows or send Updates.

**What retires:** tick loops, state files, ledger mechanics, the outbox, the run lock, the proposal queue and the
launchd plists. Estimate: about 1,500–2,200 lines retired for about 600–900 lines of workflow and activity code
(inference; not counted line by line).

## Costs and conditions

1. **The `temporalio` Python SDK is a dependency.** `AGENTS.md` requires the standard library only in `sre_core/`.
   This needs the owner's decision, for example scoping the rule to the approval check and signing code.
2. **Two more containers per product,** Temporal and Postgres, with an Authorizer configured (otherwise every request
   is allowed), mTLS, and backups. Or Temporal Cloud (pay as you go, $50 per million actions).
3. **Workflow-code discipline:** determinism (all I/O in activities), versioning (`workflow.patched()` or Worker
   Versioning), and keeping large transcripts out of history (2 MB payload limit; use a codec for PII).
4. **Side effects aren't exactly-once.** At-most-once comes from `maximum_attempts=1`. An attempt lost mid-run must
   resolve to "interrupted, check by hand", which is sre-core's current semantics.
5. **Approver identity is still Mattermost's.** Principal Attribution would record the listener's service account,
   not the human. The approval check against the Mattermost server stays, as an activity.
