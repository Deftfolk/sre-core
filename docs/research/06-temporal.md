> **Superseded in its recommendation by [`10-temporal-deep-read.md`](10-temporal-deep-read.md).**

> Research note, 2026-12-24. Produced by a research agent for the off-the-shelf rearchitecture (`docs/REMEDIATION-ROADMAP.md`); key claims spot-checked there. Vendor figures are vendor claims unless marked otherwise.

# Temporal for sre-core next to HolmesGPT

**Short answer:** Temporal is a good fit for running an incident through its stages: durable waits, approval with a timeout, one workflow per alert, and history you can audit. It does not run actions and does not replace AWX. For sre-core specifically, adopting Temporal swaps roughly 1,000 of our lines for different custom code (workflow code, a chat-to-Temporal bridge, workers) plus a stateful cluster to operate. **My recommendation is (c): adopt it later**, under the conditions in section 6.

## 0. Checking the claim that AAP has a Temporal-based orchestrator

The claim is **mostly true, with corrections**:
- **Version:** it is not 2.6. Red Hat made the "automation orchestrator" generally available on 2026‑08‑21 as a **paid add-on for AAP 2.7 or later** ([RH blog](https://www.redhat.com/en/blog/unify-it-workflows-scale-new-automation-orchestrator-ansible-automation-platform)).
- **AI steps and approvals:** it has "task agent nodes" for AI reasoning at decision points, and its workflows inherit AAP's RBAC, approval gates and audit trails (same blog).
- **Temporal:** Red Hat's marketing pages never mention Temporal ([product page](https://www.redhat.com/en/technologies/management/ansible/automation-orchestrator)). The evidence is indirect but strong:
  - Red Hat ships an image named "Automation Orchestrator Temporal Server" (`automation-orchestrator-temporal-rhel9`, version 2026.8) ([catalog](https://catalog.redhat.com/en/software/containers/ansible-automation-platform/automation-orchestrator-temporal-rhel9/6a22c67c5e9fd6fde490d929)).
  - The upstream that Red Hat pointed to, [syntara-orchestration/syntara](https://github.com/syntara-orchestration/syntara) (Apache‑2.0), describes itself as FastAPI plus "Temporal workflows". It has 27 stars and no releases.
- **Deployment:** for running it on Containerized AAP (without OpenShift), Red Hat says there is "no published timeline" ([Ansible forum](https://forum.ansible.com/t/introducing-automation-orchestrator-for-ansible-automation-platform/46221)). That implies OpenShift is required today (inference).

## 1. What Temporal brings to SRE work

- **Approval with a timeout:** a workflow can wait days at no compute cost using `workflow.wait_condition(..., timeout=...)`. Temporal's own human-in-the-loop recipe treats a timeout as a rejection ([cookbook](https://docs.temporal.io/ai/cookbook/human-in-the-loop-python)).
- **Signals vs Updates:** Signals are fire-and-forget. Updates are synchronous, can be validated before they are accepted, and are written to history only once accepted ([message passing](https://docs.temporal.io/encyclopedia/workflow-message-passing)). Updates are the right primitive for an approval.
- **One workflow per alert:** only one *open* workflow per Workflow ID can exist in a namespace. `USE_EXISTING` attaches a repeat alert to the running workflow. The reuse policy for closed workflows only checks within the retention period, 30 days by default ([IDs](https://docs.temporal.io/workflow-execution/workflowid-runid)).
- **Retries vs run-once:** Activities retry without limit by default. `maximum_attempts=1` gives a single attempt. If that attempt times out, it is not tried again ([retries](https://docs.temporal.io/encyclopedia/retry-policies), [activity execution](https://docs.temporal.io/activity-execution)). So an action that is unsafe to repeat can be made at-most-once. However, an attempt that is lost after the worker crashes leaves an unknown outcome. Some custom step still has to settle that, for example checking AWX job status (inference).
- **Other building blocks:** child workflows, the saga pattern for undo, schedules for proactive checks, and searchable custom attributes ([visibility](https://docs.temporal.io/visibility); [AI patterns](https://docs.temporal.io/ai)).
- **Who approved:** Temporal now records a server-derived **Principal** (the authenticated caller) on start, Signal and cancel events. It is off by default (`frontend.enablePrincipalPropagation`, OSS v1.31+) and in Public Preview on Cloud. Temporal says it is "an audit record, not authorization", and the docs do not say whether Update events are covered ([principal attribution](https://docs.temporal.io/principal-attribution), [changelog](https://temporal.io/changelog/workflow-execution-with-principal-attribution-pre-release)).

### sre-core component → what Temporal replaces

| sre-core custom component | Temporal replacement | Notes |
|---|---|---|
| File-based proposal queue (loses proposals on a crash) | **Full** | The proposal becomes durable workflow state |
| Run lock | **Full** | Workflow ID uniqueness, plus `USE_EXISTING` |
| Expiry / timeout = deny | **Full** | Durable timer in `wait_condition` |
| Single-use approval | **Full** | Workflow state plus an Update validator that rejects a second approval |
| Retries / "started" before acting | **Full** | Event history records ActivityTaskScheduled/Started; `maximum_attempts=1` |
| Append-only audit ledger | **Partial** | History is immutable, but only kept through retention; you need export or archival. Payloads need a codec, and Workflow IDs bypass it ([IDs](https://docs.temporal.io/workflow-execution/workflowid-runid)) |
| Alertmanager confirmation before acting | **Partial** | Temporal runs the step as an activity; the check itself stays our code |
| Postconditions | **Partial** | Same: Temporal runs and retries it, the check stays ours |
| Rate limits / loop breaker | **Partial** | Possible through workflow-level counters or an "entity workflow"; no built-in policy |
| HMAC-signed Mattermost cards, approver by account ID, deny wins | **None** | Temporal has no chat UI. Approver identity comes from Mattermost through a bridge |
| Actuator (runs the action) | **None** | Temporal only orchestrates; AWX or another runner executes |

## 2. Temporal and AI agents in 2026

- **Framework integrations:** Temporal lists 12, including the OpenAI Agents SDK, Claude Agent SDK, Pydantic AI, LangGraph, Google ADK, Strands and Microsoft Agent Framework ([Durable AI](https://docs.temporal.io/ai)). It also features an agent gateway via Nexus, with policy checks and human approval (same page).
- **OpenAI Agents SDK integration:** now a separate package, `temporalio-openai-agents`. Model calls run as activities and MCP calls run as activities ([docs](https://docs.temporal.io/develop/python/integrations/openai-agents)).
- **Python SDK:** at 1.38.0 (Dec 2026) ([releases](https://github.com/temporalio/sdk-python/releases)).
- **Samples:** [temporal-ai-agent](https://github.com/temporal-community/temporal-ai-agent) and the [AI agents workshop](https://github.com/temporal-community/ai-agents-workshop-python) (which has a human-in-the-loop demo). None of the official samples is about SRE.
- **AI SRE vendors on Temporal:**
  - **Sherlocks AI** runs on Temporal Cloud: child workflow per sub-agent, Signals for human steering, a `waiting_for_signal` search attribute, and a codec server. It describes no approval gate for remediation ([Temporal blog](https://temporal.io/blog/how-sherlocks-ai-uses-temporal-to-orchestrate-ai-agents-for-incident-resolution)).
  - **Traversal** rebuilt its agent runtime on Temporal: Updates for steering, and its own state store because history limits were hit early ([Traversal](https://www.traversal.com/blog/rebuilding-the-traversal-agent-runtime-on-temporal)).
- **HolmesGPT + Temporal:** I found no project combining them. The nearest is a Diagrid webinar that wraps HolmesGPT in Dapr-based durable workflows ([Diagrid](https://www.diagrid.io/webinars/durable-sre-investigations-putting-holmesgpt-into-production)).

## 3. How Temporal would sit next to HolmesGPT (sketch, Python SDK)

```python
# Alertmanager webhook receiver (small custom service)
await client.start_workflow(Incident.run, alert, id=f"alert-{fingerprint}",
    task_queue="sre", id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING)

@workflow.defn
class Incident:
    @workflow.run
    async def run(self, alert):
        prop = await workflow.execute_activity(holmes_investigate, alert,   # streams /api/chat,
            start_to_close_timeout=timedelta(minutes=20),                   # heartbeats per chunk,
            heartbeat_timeout=timedelta(seconds=30))                        # returns pending_frontend_tool_calls
        await workflow.execute_activity(post_card, prop, ...)               # Mattermost
        try:
            await workflow.wait_condition(lambda: self.decision is not None,
                                          timeout=timedelta(minutes=30))
        except asyncio.TimeoutError:
            return "expired"                                                # timeout = deny
        if not self.decision.approved: return "denied"
        if not await workflow.execute_activity(alert_still_firing, alert, ...): return "resolved"
        job = await workflow.execute_activity(launch_awx_job, prop,
            retry_policy=RetryPolicy(maximum_attempts=1), ...)
        return await workflow.execute_activity(check_postcondition, job, ...)

    @workflow.update
    async def decide(self, d: Decision): self.decision = d
    @decide.validator
    def _v(self, d): ...   # rejects a second decision or an approver not on the list
```

Each frontend-tool resume (sending `frontend_tool_results`) would be another activity call.

**Pitfalls:**
- **Determinism:** workflow code runs in a sandbox and may make no I/O or clock calls ([sandbox](https://docs.temporal.io/develop/python/best-practices/python-sdk-sandbox)). All HolmesGPT, LLM, Mattermost and AWX calls must be activities.
- **Size limits:** the default limits are 2 MB per payload, and 50 MB or 51,200 events per history ([defaults](https://docs.temporal.io/self-hosted-guide/defaults)). Store HolmesGPT transcripts outside history, using external storage ([converters](https://docs.temporal.io/develop/python/converters-and-encryption)).
- **PII:** kubectl output can contain secrets or PII. Use a PayloadCodec and a codec server ([encryption](https://docs.temporal.io/develop/python/data-handling/data-encryption)). Keep PII out of Workflow IDs and search attributes.
- **Versioning:** changing workflow code requires `workflow.patched()` or Worker Versioning ([versioning](https://docs.temporal.io/develop/python/versioning)).

## 4. Temporal vs AWX/AAP, Argo, StackStorm and Rundeck

- **Complements vs substitutes:** Temporal and AWX are **complements**. Temporal is a code-first orchestrator; AWX runs Ansible. Zscaler's pattern is to wrap existing Ansible, Terraform and Argo CD as leaf activities ([Temporal blog](https://temporal.io/blog/orchestration-powered-by-temporal-at-zscaler-wrap-dont-rewrite)).
- **AWX workflows:** they already have **approval nodes** with a timeout that auto-denies ([AWX docs](https://docs.ansible.com/projects/awx/en/24.6.1/userguide/workflow_templates.html)). Together with AWX RBAC and job history, that covers much of what Temporal would add.
- **AAP orchestrator:** for an AAP shop on OpenShift, it is Temporal already packaged with AI nodes and governance, so a separate Temporal is largely unnecessary (inference).
- **Argo Workflows:** a suspend template with intermediate parameters works as an approval, and a duration gives a timeout ([Argo](https://argo-workflows.readthedocs.io/en/latest/intermediate-inputs/)). It is Kubernetes-native and container-step oriented.
- **StackStorm:** `core.ask` inquiries can restrict who may answer by user or role. Note that a "False" answer still counts as success unless you branch on the response value ([docs](https://docs.stackstorm.com/inquiries.html), [discussion](https://github.com/StackStorm/st2/discussions/5542)). It is an event-driven runbook engine closer to our use case, but its momentum is low (inference). I did not research Rundeck in depth.
- **Self-hosted Temporal cost:**
  - Frontend, history, matching and worker services (Helm puts each in its own pod).
  - Postgres, MySQL or Cassandra. **Elasticsearch is no longer required**: SQL visibility has worked since v1.20 ([visibility](https://docs.temporal.io/visibility), [deployment](https://docs.temporal.io/self-hosted-guide/deployment)).
  - The Web UI supports OIDC SSO through `TEMPORAL_AUTH_*` variables.
  - The server allows *every* request until you configure an Authorizer and ClaimMapper (a default JWT/JWKS mapper exists) ([security](https://docs.temporal.io/self-hosted-guide/security)).
- **Temporal Cloud pricing:** pay-as-you-go has no base fee; $50 per million actions; storage $0.042/GBh active and $0.00105/GBh retained; Business plan from $500/month ([pricing](https://temporal.io/pricing)). Our incident volume would cost very little (inference).

## 5. Approval UX

- **How a decision gets in:** a bridge (Mattermost or Slack webhook, a web UI, or an AWX approval) calls `handle.execute_update("decide", ...)`.
- **Signal identity:** by default it is **not authenticated**. The `identity` field is client-supplied ("The identity of the worker/client") ([proto](https://raw.githubusercontent.com/temporalio/api/master/temporal/api/workflowservice/v1/request_response.proto)). Principal Attribution fixes this only for the *Temporal API caller*.
- **Consequence:** with a chat bridge, the Principal would be the bridge's service account, not the human (inference). Temporal's authz is per namespace (read/write/worker/admin), not per workflow or per approver.
- **Still custom:** the chat-to-Temporal bridge, checking the approver's account ID and the card's integrity, "deny wins", posting cards, and the Alertmanager and postcondition checks.

## 6. Recommendation for sre-core: (c) adopt later

**Why not now:**
- The goal is less custom code. Temporal removes maybe ~600–900 of the ~1,800 lines in our remediation path: `proposals.py`, parts of `actuator.py`, the lock and expiry logic in `runner.py` and `cards.py` (estimate).
- It adds workflow and activity code, a chat bridge, workers, codec and versioning discipline, plus a stateful cluster (or a Cloud dependency).
- It also breaks our standard-library-only core rule, since the `temporalio` SDK is a dependency.
- Most importantly, AWX workflows already give us durable approval with timeout-deny, RBAC, job history and a single run per launch. The crash-losing queue and the run lock disappear if the proposal is handed to AWX straight away (the parallel AWX research should confirm this).

**Adopt later if any of these become true:**
1. Incidents become multi-step and long-running: investigate → approve → act → verify → escalate or undo, across several tools. AWX workflows get awkward there.
2. We need durable *investigations* (resuming HolmesGPT runs, proactive schedules beyond the HolmesGPT Operator).
3. A product is an AAP-on-OpenShift shop. Then use AAP's orchestrator (Temporal inside) rather than our own Temporal.
4. Principal Attribution goes GA and covers Updates, so per-user OIDC tokens could make Temporal history the approver audit trail.

**Ruled out or caveated:**
- No HolmesGPT + Temporal integration exists.
- The AAP orchestrator's Temporal basis is inferred from the image name and the upstream repo, not stated by Red Hat.
- AAP 2.6 does not have the orchestrator.
