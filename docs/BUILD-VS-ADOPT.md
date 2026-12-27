# Build vs adopt: which parts of sre-core should be off-the-shelf

> **Historical (superseded by sre-core 3.0).** This document plans the 1.x/2.x actuator, catalog and Temporal
> design, which 3.0 removed: remediation is HolmesGPT's own upstream tools, approved from chat (`docs/MIGRATION-3.0.md`).

Written 2026-12-24, after the owner asked to stop writing custom code and reinventing wheels. It is based on five
research notes (`docs/research/06-temporal.md`, `07-awx-aap-executor.md`, `08-glue-and-guardrails.md`,
`09-mattermost.md`, `10-temporal-deep-read.md`). The claims
the decision rests on were re-checked against source code or primary pages (marked ✔). This document revises the
build assumptions in `docs/REMEDIATION-ROADMAP.md`.

## Summary

- **Most of what surrounds the investigator can be off-the-shelf today:** data sources, skills, tracing, token
  budgets, redaction, alert grouping, notifications, secrets and cluster policy. sre-core should stop building those
  and configure existing tools instead.
- **Governed execution has no free, maintained, off-the-shelf answer:**
  - **Upstream AWX** hasn't released since 24.6.1 (2 Jul 2024) ✔. Its release workflows were removed on
    2026-11-16 ✔, and its operator is frozen at 2.19.1 ✔.
  - **Red Hat AAP** does the job well, but it's a paid subscription and needs a RHEL VM with 16 GB or more.
  - **Argo Workflows** auto-resumes when an approval times out. **StackStorm** is slow-moving. **Keptn** is archived.
    Robusta's classic runner has no approval workflow.
  - **Temporal** is an orchestrator, not an executor, and doesn't authenticate approvers by default. But it *is* the
    off-the-shelf answer to the durability machinery around execution (section 4).
- **No open-source tool approves inside chat with sre-core's guarantees:** bot-authored unedited card, approver by
  account ID, deny wins.
  - HolmesGPT's open-source Slack bot is an open request (#2722 ✔).
  - Mattermost's own tools don't fit either. The Agents plugin lets only the original requester act on a tool call
    (`ErrNotRequester` ✔). Interactive buttons reach an external URL unsigned. A click also isn't stored in
    Mattermost the way a reaction is, so the actuator couldn't read the decision from the chat server. Removing the
    buttons after a click marks the card as edited ✔. **Keep reactions.**
- **Mattermost can replace chat and incident code, but mostly on a paid edition** (section 5):
  - Alertmanager's `mattermost_config` replaces the paging posts.
  - The Agents plugin, behind a small adapter to HolmesGPT, replaces the WebSocket client and most of the
    conversation code. On the free Team Edition it works in direct messages only; channels need Professional.
  - Playbooks replaces the GitHub incident records and fills the timeline gap. It needs Professional or higher ✔
    (v2 refuses to start without it).
- **Recommendation: adopt everywhere except governed execution.** Keep sre-core's actuator and chat approval. It's
  already built and tested, it's what differentiates sre-core from NeuBird, and nothing replaces it. Fix its
  defects (R0) and retire the custom code around it.
- **Temporal as the backbone (revised after reading its docs in depth, section 4).** sre-core's largest body of
  custom *infrastructure* code is its durability machinery: tick loops, state files, retries, cooldowns, the ledger,
  the outbox, the run lock, the proposal queue. That is what Temporal replaces, and it's where today's defects are
  (D1–D4). Recommended, subject to two owner decisions: the `temporalio` dependency, and running Temporal + Postgres.
- **No AAP.** sre-core already executes with plain `ansible-playbook` (free ansible-core). What AAP adds (approval,
  RBAC, audit, a UI) duplicates the actuator and Mattermost approval, and it costs a subscription plus a RHEL VM.
  Instead, **push guard and execution logic into built-in Ansible features rather than Python** (section 1a), so the
  actuator shrinks to what Ansible can't do. AAP stays an option only for an enterprise that already runs it.

## 1. Verdict for each component

| Area | Today (custom) | Verdict | Off-the-shelf choice | Custom code left |
|---|---|---|---|---|
| Data sources: logs, traces, APM, Kubernetes, ArgoCD, GitHub | Observer toolsets (Podman/launchd) | **Adopt** | HolmesGPT built-in toolsets and MCP, enabled per pack | None. The observer stays only for Podman/launchd hosts. |
| Runbooks and learned knowledge | 8 skills | **Adopt** the mechanism, keep the content | HolmesGPT `SKILL.md` + git-synced `skill_repos`. Reviewed postmortem learnings merged as PRs. | The skills themselves |
| Redaction before the model | Observer-only redaction | **Adopt** | LiteLLM proxy + Presidio. HolmesGPT uses `OPENAI_API_BASE`, and every message's content is masked, tool results included ✔ | Regex recognizers for secrets (config). LiteLLM's secret detectors are enterprise-only. **Pin LiteLLM by digest:** it was compromised twice in 2026 ✔ |
| Token and cost budgets, rate limits per product | Bridge daily caps | **Adopt** | LiteLLM virtual keys with budgets (MIT tree) | None |
| Agent tracing | Bridge counters | **Adopt** | HolmesGPT OTel → Langfuse | None |
| Alert grouping, dedup, inhibition | Bridge polling plus per-fingerprint state | **Adopt** | Alertmanager `group_by`, inhibition, routes | — |
| Alert intake (webhook → investigation) | Bridge polling loop | **Keep, slimmed** | Not in HolmesGPT: it only pulls, and Operator alert triggers are "planned". `holmes-alert-bridge` (Apache-2.0) is single-vendor and unverified. | A small webhook → `/api/chat` receiver (~200–400 lines), replacing the polling loop |
| Notifications to chat and paging | Bridge webhook posts, critical relay (`paging.py`) | **Adopt** | Alertmanager `mattermost_config` / `slack_config` / `msteams_config`; HolmesGPT Operator destinations; Mattermost message priority and acknowledgement (Entry and above) | None for one-way posts |
| Interactive Q&A in chat | Bridge conversations + hand-rolled WebSocket (`conversations.py`, `websocket.py`, `slash.py`) | **Adopt** on Mattermost | The Mattermost Agents plugin with an `openaicompatible` service pointed at a shim in front of HolmesGPT's `/api/chat`, with the agent's tools turned off. On Team Edition this works in direct messages only; channels need Professional. No open-source HolmesGPT Slack bot exists (#2722). | A shim of ~150–300 lines (chat-completions in, `/api/chat` behind; kill switch, rate limit, one run at a time). Replaces ~750 lines. |
| Approval in chat bound to identity | `actuator.py` approval check, signed cards | **Keep** (differentiator) | Nothing open source meets it. Mattermost buttons are unsigned to external URLs, leave no record on the server, and editing them out marks the card edited ✔. Agents tool approval accepts only the requester ✔. | Existing code (R0 fixes) |
| Governed execution: catalog, guards, at most once, ledger | Actuator, runner, guards, executors | **Keep the approval core; move the rest into Ansible** | ansible-core: `ansible-playbook --check --diff`, then apply (section 1a). AAP is not needed. | Approval check, rate limits, loop breaker, catalog ceiling, `started` ledger (R0 fixes) |
| Policy at the target | Catalog + plugins | **Adopt** at the target | Kyverno `ValidatingPolicy` / native `ValidatingAdmissionPolicy` for Kubernetes; AAP OPA policies for hosts | Policies (config) |
| Secrets | 0600 files | **Adopt** when on Kubernetes | OpenBao (MPL-2.0) + External Secrets Operator | None |
| Eval gate | `evals.py`, `eval_runner.py` | **Keep for now** | HolmesGPT's harness needs a source checkout and an OpenAI/Azure judge. promptfoo could drive `/api/chat`. | Existing code. Revisit with a promptfoo port only if it removes code. |
| Deploy | Ansible + launchd + Podman on macOS | **Adopt on Kubernetes**, keep the macOS path while products need it | HolmesGPT Helm chart, kube-prometheus-stack, LiteLLM/Presidio charts | Values files instead of roles |
| Incident records, timeline, postmortems | GitHub issues (`incident.py`, `github.py`) | **Adopt on Mattermost Professional or higher**, else keep | Mattermost Playbooks: runs over REST, status updates, timeline, retrospectives. It has no inbound alert trigger or idempotency key. Grafana OnCall OSS and Dispatch are archived. | The fingerprint → run mapping (~250 lines) plus a Playbooks client (~80); HolmesGPT drafts the retrospective text |

## 1a. Built-in Ansible instead of Python

The action playbooks already run through `ansible-playbook`. These roadmap items become built-in Ansible features in
the core's action playbooks, not new Python:

| Need | Built-in Ansible |
|---|---|
| Dry-run with a diff on the card (R2.2, R0.8) | `--check --diff`; the diff is posted and its hash signed |
| Alert still firing before acting | the `uri` module against the Alertmanager API, then `assert` |
| Postcondition: alert resolved within 10 min (R0.4) | `uri` with `until` / `retries` / `delay`; failure fails the run |
| Undo on failure (R1.2) | `block` / `rescue` in each action playbook |
| Progressive rollout (R2.5) | `serial` plus `max_fail_percentage` |
| Concurrency and blast-radius caps (R2.6) | `throttle`, `--limit`, the inventory |
| Kubernetes actions (R2.3) | `kubernetes.core.k8s`, `k8s_scale`, `k8s_drain` with the actuator's scoped kubeconfig |
| Secrets (R4.8) | `community.hashi_vault` lookup (works with OpenBao) |
| Audit export (R2.7, partly) | callback plugins (JSON log, Splunk/Logstash) |

**What stays in Python:** only what Ansible can't do safely:
- reading and verifying the Mattermost approval (invariant 1);
- the rate limits, loop breaker and catalog ceiling, which need the ledger across runs;
- recording `started` before running the playbook exactly once.

## 2. The options

1. **Adopt around the actuator (the fallback if Temporal's conditions in section 4 are declined).** Configure the off-the-shelf pieces in section 1, keep and fix the
   actuator's approval core, and move guard and execution logic into built-in Ansible features (section 1a). No AAP.
   - **Custom code shrinks:** the WebSocket client, the polling loop, budget accounting and redaction in the
     investigation path are retired, and much of the observer goes once products run on Kubernetes.
   - **What stays custom:** the one thing no tool provides.
   - **Invariants:** all kept.
2. **Full adopt: AAP as the only executor and approver.** This removes the actuator, cards and guards, and leaves
   three or four short playbooks (pre-check caps, Alertmanager still firing, postcondition).
   - **Requires:** an AAP subscription and a RHEL VM for every product, including the single-host macOS ones.
   - **Invariants that change:**
     - Approval moves out of chat into AAP.
     - "Deny wins" becomes "first decision wins".
     - The two-person rule holds only by RBAC separation.
     - Concurrency is per template, not per target.
     - The signed card and per-product signature domain disappear.
   - **Process:** this is a contract change, so a major version.
3. **Option 1 with Temporal as the backbone (recommended if the two conditions in section 4 are accepted).**
   - **The stack:** HolmesGPT investigates, Alertmanager handles intake, Mattermost handles chat and approval,
     ansible-core executes, and Temporal makes it all durable.
   - **What Temporal replaces:** the tick loops, state files, ledger mechanics, outbox, run lock and proposal queue.
     It also covers undo, escalation and paging (sagas and timers), HA (Postgres), and a console (the Web UI).
   - **What stays custom:** the workflow and activity code, which is the product logic, plus a thin webhook receiver
     and a thin Mattermost reaction listener.
   - **Invariants:** all kept, including approval read from the Mattermost server.

## 3. HolmesGPT integration under option 1

- **Proposals:** keep `frontend_tools` pause mode, so HolmesGPT never holds a write path.
- **AAP's MCP server isn't an allowlist.** It has no template allowlist ✔ (verified in the research against its
  source); the token's RBAC is the only limit. If HolmesGPT is ever given AAP's MCP server, the token must belong to
  a user whose only grant is Execute on approval-first workflow templates.
- **Never give the investigator a token that can approve, launch inner job templates, run ad hoc commands or edit
  templates.**

## 4. Temporal: the durability backbone (revised)

The first pass (`06-temporal.md`) measured Temporal only against the remediation path, and said "adopt later". A
direct reading of the docs (`10-temporal-deep-read.md`) changes that.

**What it replaces.** Most of sre-core's custom infrastructure code is durability machinery, and each piece maps to a
documented Temporal primitive:

| sre-core plumbing | Temporal |
|---|---|
| Tick loops (bridge 120 s, actuator 60 s via launchd), health-check slots | Schedules: overlap policy, pause, trigger, backfill |
| `state.json`, `open.json`, `guards.json`, the outbox | Workflow state, persisted in Postgres |
| One incident per fingerprint, dedup, cooldowns, retries | Workflow ID = fingerprint (`USE_EXISTING`), timers, retry policies |
| `started` before acting, `interrupted` after a crash, at most once | Activity events, `maximum_attempts=1` |
| A proposal queue that loses requests (D3), the run lock | Workflow state; ID uniqueness |
| Rate limits, loop breaker, per-target concurrency | An entity workflow per action and target |
| Approval expiry, escalation, paging on guard trips (R1.4), undo (R1.2) | The approval pattern (timeout then escalate), timers, saga compensations |
| HA and restart survival (R4.4), a console (R4.10) | Postgres persistence and stateless workers; Web UI with OIDC and search attributes |

**What it doesn't replace:**
- **Executing actions:** ansible-core runs inside an activity.
- **Approver identity:** Principal Attribution would record the listener's service account, not the human. The
  decision is still read from the Mattermost server in an activity (invariant 1).
- **The product logic:** what to investigate, which action, the approval rules.

**An alternative to `frontend_tools`:** the Nexus agent gateway pattern (an MCP server in which each tool call is an
Update, checked against policy and held for a person) maps onto HolmesGPT, which consumes MCP servers. It's worth
evaluating later. In the demo, identities travel unsigned.

**Footprint:** Temporal documents a small setup of one `temporal` container running all four services in one process,
plus Postgres and the Web UI. On a single host that means two more containers in the pod. SQLite and `start-dev` are
for development only. Temporal Cloud is an alternative.

**Conditions (owner decisions):**
1. **Allow the `temporalio` SDK** as a dependency of the orchestration layer. `AGENTS.md` currently requires the
   standard library only in `sre_core/`. One option: keep the rule for the approval check and signing code.
2. **Run Temporal + Postgres per product,** with an Authorizer configured (the default allows every request), mTLS,
   backups, and a codec for PII in history. Or use Temporal Cloud.

**Rough size:** about 1,500–2,200 lines of plumbing retired for about 600–900 lines of workflow and activity code
(estimate).

## 5. Mattermost in detail

Based on `docs/research/09-mattermost.md`. Mattermost server v12.2.1, Playbooks v2.13.0, Agents v2.16.0.

**Editions:**

| | Team Edition | Entry | Professional | Enterprise |
|---|---|---|---|---|
| Cost | Free, open source, under 250 users, no SSO | Free, commercial licence; caps of 5 runs and 250 agent queries a month, 10,000 messages of history, under 50 users; community support only | Paid | Paid |
| Playbooks | None (ended in v11) | Capped | Yes | Yes, plus stats and private playbooks |
| Agents | Direct messages only | Capped | In channels, access controls | Remote MCP, tool policies |

Entry's caps rule it out for alert-driven use. Using Playbooks and Agents in channels means Professional. List
prices weren't checked.

**Verdicts for each module:**

| Module | Mattermost feature | Edition | Verdict | Custom left |
|---|---|---|---|---|
| `paging.py` (134) | Alertmanager `mattermost_config`, message priority | Any | Replace | ~0–40 |
| `websocket.py` (122) | Agents plugin | Team (DMs) or Professional | Replace | 0 |
| `conversations.py` (490) | Agents plugin + shim | Professional for channels | Partly | ~150–300 shim, plus ~60 for the reaction listener |
| `slash.py` (136) | Agents chat; checklist slash commands | — | Partly | 0–136 |
| `github.py` (220) | Playbooks REST | Professional or higher | Replace, or keep on Team Edition | ~80 |
| `incident.py` (330) | Playbooks runs, timeline, retrospective | Professional or higher | Partly | ~250 |
| Actuator approval, `cards.py`, `approvals.py` | None suitable | — | Keep | ~720 |
| `chatops.py` (156) | — | — | Keep, add playbook setup | ~180 |

**Net effect:** about 35–45% less Mattermost-related code (estimate). The approval invariant is unchanged.

**Webhook posts:** these can be told apart from bot posts reliably (`from_webhook` is set by the server and stripped
from API posts). The exception is Shared Channels.

## 6. What changes in the roadmap and issues if option 1 is chosen

- **R0 stays as is:** fixes to code we keep.
- **R1 stays,** unless AUTO-NOTIFY is dropped (an open owner decision).
- **R2:**
  - R2.2, R2.3, R2.5 and R2.6 become built-in Ansible features in the action playbooks (section 1a), not Python.
  - R2.7 (hash-chained ledger) stays.
- **R0:** R0.4 (postcondition) and the Alertmanager confirmation move into playbook tasks where possible.
- **R1:** R1.2 (undo) becomes `block`/`rescue` in the action playbooks.
- **R3 becomes configuration where possible:**
  - R3.1 becomes a webhook receiver plus Alertmanager grouping.
  - R3.4 and R3.5 become reviewed skills in `skill_repos`.
  - R3.6 becomes enabling HolmesGPT toolsets.
  - R3.7 becomes LiteLLM + Presidio.
- **R4:**
  - R4.7 becomes Langfuse + LiteLLM budgets.
  - R4.8 becomes OpenBao + ESO.
  - R4.6 becomes Kyverno at the cluster; on hosts, a narrow inventory and sudoers.
  - R4.3 becomes the HolmesGPT Helm chart.
  - R4.1 (chat): on Mattermost, the Agents plugin plus a HolmesGPT shim. Slack and Teams stay custom until upstream
    ships an open-source bot.
- **R3 and Mattermost:** if the edition is Professional or higher, the incident records move to Playbooks (timeline,
  retrospectives). Otherwise they stay as GitHub issues.
- **Retire:** the bridge's hand-rolled WebSocket, `paging.py`, the polling loop and the budget accounting, as each
  replacement lands.

## 7. Decisions (2026-12-24, made under the owner's delegation: "make best decisions")

1. **Architecture: option 3.** HolmesGPT investigates, Alertmanager takes in alerts, Mattermost handles chat and
   approval, ansible-core executes, and Temporal is the durability backbone.
   - The migration is incremental. The current path keeps working until each part is replaced, and releases stay
     compatible.
2. **No AAP.** Execution stays `ansible-playbook`. Guard and execution logic moves into built-in Ansible features
   wherever Ansible can do it (section 1a).
3. **`temporalio` is allowed, but only in the orchestration package `sre_core/flow/` and its worker.**
   - The approval check, signing, guards, catalog and pack code stay standard library only.
   - They must import and pass their tests without `temporalio` installed.
   - `AGENTS.md` records the scoped rule.
   - Pinned with hashes in `requirements-flow.txt`. The worker runs on the host, like the launchd actuator, because
     it holds the signing key and runs playbooks there. It runs in a virtual environment on the Python that
     already runs ansible-core (3.11 or newer, ansible-core's own controller requirement), not on macOS's
     `/usr/bin/python3`.
4. **Temporal is self-hosted in the agent's Podman pod** (the pod sre-core's install role already deploys), following
   Temporal's small-deployment shape:
   - one `temporal` server container (all services in one process) plus one Postgres container;
   - both pinned by digest in `images.json`;
   - `NUM_HISTORY_SHARDS` fixed at 512 on first start;
   - bound to loopback.
5. **A Temporal message is never the approval.**
   - Other containers share the pod's network (HolmesGPT among them) and could reach the Temporal API, and Temporal
     authorizes every request by default.
   - So an approval Update only wakes the `Action` workflow. An activity then re-reads the card's reactions from the
     Mattermost server and applies the full approval check (invariant 1: bot-authored, unedited, top-level card;
     approver by account ID; deny wins).
   - A forged Update can't cause an action.
6. **The core must work on Mattermost Team Edition,** the free, open-source edition.
   - Incident records stay as GitHub issues, since Playbooks needs Professional.
   - The Agents plugin isn't adopted yet; Team Edition limits it to direct messages.
   - Playbooks and Agents may come later as *optional* pack features for Professional or higher.
7. **LiteLLM + Presidio and Langfuse are optional per product,** not required by the core. They're heavy for a
   single host.
8. **Autonomy stays APPROVE-only** until the R1 guards exist. `CONTRACT.md` is unchanged.
9. **The safety defects D1–D4 are fixed in the current code first,** because released images already run it.
10. **OpenShell is mandatory (the owner's decision, 2026-12-25; revised the same day after reading OpenShell's
    docs).** In production, HolmesGPT always runs in an OpenShell sandbox:
    - non-root, Landlock, a deny-by-default egress policy per binary;
    - credentials only as placeholders, which the supervisor swaps for the real value on the allowed endpoints only.

    **One gateway per product, with the SRE agent in its own `sre` workspace.** A workspace is OpenShell's isolation
    unit: its own sandboxes, providers, profiles and policies, and on Kubernetes its own namespace.
    - **`external`:** a product that already runs a gateway gives the core its CLI wrapper and CA. The core converges
      the `sre` workspace on it.
    - **`bundled`:** for a product without a gateway, the core provisions one (one k3s pod, the pinned Agent Sandbox
      controller, the signed chart). It becomes the product's gateway, and other agents can use it in their own
      workspaces.
    - Products never share a gateway.

    **Config by upload.** HolmesGPT's rendered config and skills reach the sandbox with `openshell sandbox upload` (to
    `/sandbox/sre-agent`), never through host mounts. That's identical on a Podman k3s, on Kubernetes and on OpenShift
    (4.19+, no privileged SCC).

    **Evals.** The eval keeps a plain, capability-free container, because it replays fixtures only.

    **What changed.** Pod placement is refused since 1.0 (`CONTRACT.md` section 1). 1.1 adds `external` and the
    workspace.
