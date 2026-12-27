# Remediation and enterprise readiness: assessment and roadmap

> **Historical (superseded by sre-core 3.0).** This document plans the 1.x/2.x actuator, catalog and Temporal
> design, which 3.0 removed: remediation is HolmesGPT's own upstream tools, approved from chat (`docs/MIGRATION-3.0.md`).

Written 2026-12-24, from four research passes (a code audit of this repository, a HolmesGPT deep dive, a NeuBird
teardown and a survey of about 20 AI SRE vendors) and a follow-up on HolmesGPT after Robusta's acquisition. Code
claims were checked against `main` at `175d6c8`. Vendor numbers are the vendors' own unless marked otherwise; none
has been independently verified. The research notes themselves are in [`docs/research/`](research/README.md).

> **Revised by [`docs/BUILD-VS-ADOPT.md`](BUILD-VS-ADOPT.md):** the owner wants no custom code where an existing tool fits. That document says which roadmap items become configuration of off-the-shelf tools and which stay custom.

## Summary

- **Yes, sre-core can remediate, and the hard part is already built.** Here is the path: an alert comes in,
  HolmesGPT investigates and calls `propose_*`, the actuator signs a card, an approver reacts, the actuator
  re-checks every guard, the Ansible playbook runs, and the outcome is posted. This path works and is tested. The
  approval check is stronger than any approval model found in the market.
- **Only the APPROVE level exists.** Most of what `CONTRACT.md` promises beyond APPROVE is still missing: AUTO-NOTIFY,
  undo, the grounded veto, graduation, paging when a guard trips, the outcome metric and the "learns" loop.
- **Five defects in the existing path come first.** The actuator ignores the kill switch. `restart_workload` crashes
  through the real CLI. A crash can lose queued proposals. A failed postcondition doesn't page anyone. No eval case
  ever expects a proposal, so the remediation path is never evaluated.
- **NeuBird is far broader but doesn't document remediation.** It covers 40+ data sources, memory, topology, alert
  clustering, Slack/Teams and an incident-command mode. Its documented product recommends fixes and doesn't execute
  them. Its "Earned Write Access" framework is a draft that contradicts itself.
- **Where sre-core can win:** remediation that a customer can verify and govern, fully self-hosted. That means a
  model that can only propose, a deterministic catalogued actuator, signed single-use approvals tied to the
  approver's identity, evidence-based autonomy levels and a signed eval gate. Execution is rare in this market, and
  where it exists the approval model is coarse.
- **Where sre-core loses today:** breadth and platform. It runs only on macOS with Podman, Mattermost and Alertmanager,
  on a single host with files as its database. It has no topology, change timeline, incident memory, ITSM
  integration, Slack/Teams, SSO or UI.
- **HolmesGPT is the right investigator, with a vendor risk.** Freshworks acquired Robusta on 2026-10-28, and 12 of
  HolmesGPT's 13 maintainers are Robusta staff. Keep the coupling thin (only the `/api/chat` contract) and keep
  execution and approval entirely outside HolmesGPT. See section 3.

## 1. Where sre-core stands

### What works (keep it)

| Area | Evidence |
|---|---|
| Propose-only model | HolmesGPT has no write credential, container socket or HMAC key. Proposals go through `frontend_tools`, with targets as an enum checked against the catalog (`sre_core/proposals.py:41-112`). |
| Approval verification | The card must be from the bot, not a webhook, unedited and top-level. Its text must match the signed action, and the reaction must come within the time window from an approver by account ID. A deny wins, and the two-person rule applies (`sre_core/actuator.py:215-304`, tested). |
| Execution-time guards | Run in this order: approval, validation, level ceiling, loop breaker, rate limits, loop check, Alertmanager confirmation, product gates (`sre_core/runner.py:156-194`). |
| At-most-once execution | `started` is written to the ledger before acting, and nothing is retried. |
| Supply chain | Signed per-product domains, attested multi-arch images, and an eval gate bound to the config checksum, image and model. |
| Injection resistance | Alert text and questions are fenced. The real defence is structural: enum targets, catalog alert rules, Alertmanager confirmation and a human approval. This is the defence that published 2026 log-injection research says actually holds (section 4). |

### Defects in the path that exists today

| # | Defect | Evidence | Effect |
|---|---|---|---|
| D1 | The actuator never checks the kill switch | no `disabled`/kill check in `runner.py`, `actuator.py`, `__main__.py` | A card approved while the agent is switched off still runs |
| D2 | The CLI passes no `extra` | `__main__.py:26` calls `runner.from_files(...)`; `executors.py:130` needs `lock_program`, `lock`, `openshell_cli` | `restart_workload` fails with a KeyError through the real entry point. The Alertmanager confirmation also gets no auth headers, so against an authenticated Alertmanager it never confirms. |
| D3 | The proposal queue can lose requests | `proposals.take()` unlinks each file as it reads it (`proposals.py:210`) | A crash between `take` and the ledger write loses the proposal |
| D4 | A failed postcondition is only audited | `runner.py:205-220` | The contract requires a critical page; no one is told |
| D5 | No eval case expects a proposal | all four `evals/cases/core-*.json` have `"proposal": null` | The positive remediation path is never evaluated |
| D6 | The outcome metric is never exported | `action_counters` (`actuator.py:404`) has no caller and no `level` label | The contract's `*_action_outcomes_total{action,level,outcome}` doesn't exist |
| D7 | The loop breaker can't be reset | `reset_breaker` (`guards.py:112`) has no caller | The owner has to hand-edit `guards.json` |
| D8 | Dry-run never runs `--check` | the engine stops before the executor in dry-run (`actuator.py:470`) | Dry-run proves less than it claims |
| D9 | There are two signing paths | bridge-signed (`bridge/lib/approvals.py:148-190`) and actuator-signed (`runner.py`) | Bridge-signed proposals have no `trigger`, so the Alertmanager confirmation never applies to them |

### Contract status

| `CONTRACT.md` item | Status |
|---|---|
| APPROVE, rate limits, Alertmanager confirmation, eval gate | Implemented and tested |
| Loop breaker | Partial: doesn't page, can't be reset (D7) |
| Preconditions | Partial: the deploy lock exists only inside `restart_workload`, and the kill switch is ignored (D1) |
| Postcondition, then a critical page | Partial (D4) |
| AUTO-NOTIFY, undo on ❌, grounded veto, graduation | Missing (`CEILING_LEVELS = {"APPROVE"}`; the catalog accepts an `undo` key but nothing reads it) |
| Learns: postmortem and draft eval case | Missing |
| Outcome metric | Missing (D6) |

### Lock-ins and scale limits

- **Platform:** macOS/launchd, Podman (the actuator reaches the bridge through `podman exec … --flag` and parses the
  last JSON line of stdout), a single host on loopback, and Mattermost only (`pack.py:236` rejects any other chat).
- **Alert intake:** Alertmanager polling only. The pack accepts `alertmanager.intake: webhook`, but there is no
  receiver for it.
- **Actions:** one parameter, `target`, which must be a named catalog target. Actions can't take parameters (scale to
  N, roll back to a version), and the only built-in executors are `ansible_playbook` and `restart_workload`.
  `rollback_pins` has a validator but no executor.
- **State:** JSON files rewritten whole on each save, and `audit.jsonl` re-read in full on every check with no
  rotation. There is no high availability, and the single actuator is a single point of failure.
- **Plugins:** arbitrary Python loaded into the actuator next to the signing key, with no signature or allowlist.
- **Tests:** the bridge has about 3,000 lines with 7 tests, and there is no end-to-end test (PLAN E2).

## 2. HolmesGPT: what to rely on and what not to

Pinned at 0.50.0 (2026-12-19), the latest release. Apache-2.0, CNCF Sandbox.

**Rely on upstream for:**
- The investigation loop (parallel tool calls, spilling oversized results, history compaction).
- Model breadth through LiteLLM, and the MCP client.
- `custom_toolsets` and `custom_skill_paths`.
- OpenTelemetry and Langfuse traces, with token and cost metadata.
- **`frontend_tools` pause mode as the proposal channel.** It isn't gated by the new
  `ENABLE_CHAT_API_TOOL_APPROVAL` flag in 0.50. It requires `stream=true`, and tool names must not collide with
  built-in tools.

**Don't rely on upstream for execution or approval:**
- Upstream approval is enforced inside the HolmesGPT process. Its JWTs prove that HolmesGPT proposed the call, not
  who approved it, and no approver identity is stored.
- The Kubernetes Remediation MCP warns in its own docs that "the approval is enforced by Holmes, not by the server".
  Anyone holding its token can make changes. **Never install it into the investigator.** Borrowing its policy ideas
  for our catalog is fine: a fixed auto/human split per tool, argv allowlists and a target policy for diagnostics.
- There's no upstream remediation roadmap. The click-to-fix issue (#490) and the bash-with-permission issue (#616)
  were closed as stale on 2026-12-22.

**Upstream gaps we must fill ourselves:**
- Per-user RBAC (upstream has one shared API key).
- A tamper-evident audit trail.
- PII and secret redaction before data reaches the model.
- Incident memory (upstream's skill suggestion is a Robusta SaaS feature).
- Topology (upstream removed kube-lineage in 0.43) and change correlation.
- Deterministic claim-grounding (upstream's guard is a prompt).

**How often `/api/chat` changes:**
- `/api/investigate` was removed in 0.22.
- `follow_up_actions` was removed in 0.46.
- The approval fields have been behind an environment flag since 0.50.
- Contract tests for the pause/resume shapes are needed on every digest bump (item R0.9).

## 3. HolmesGPT upstream risk after the acquisition

Freshworks announced on 2026-10-28 that it had acquired Robusta Dev Ltd. The announcement doesn't mention HolmesGPT,
open source or CNCF. Robusta's own post says "little changes today".

**What has happened since, as observed (2026-12-24):**

| Period | Commits on master | Merged PRs | Stable releases |
|---|---|---|---|
| Sep 2 – Oct 27 (8 weeks before) | 82 | 79 | 5 (0.41–0.45) |
| Oct 28 – Dec 24 (8 weeks after) | 73 | 76 | 5 (0.46–0.50) |

- **Velocity is flat.** Weekly commits dipped to 2–5 in late November to early December, then recovered to 12–14.
- **License and governance haven't changed.** It's still Apache-2.0, in the `HolmesGPT` GitHub org, a CNCF Sandbox
  project (accepted 2025-10-08) with no incubation application. `MAINTAINERS.md` last changed in substance on
  2026-10-12.
- **No features moved from open source to SaaS.** No toolsets were removed and no "Enterprise" wording was added.
- **No community alarm.** No issue mentions the acquisition, and no fork has traction. The concern found in public
  commentary comes mostly from rival vendors.
- **Contributions are already single-vendor.** About 12 of 13 maintainers are Robusta, now Freshworks. Since the
  deal, the only merged PRs from outside Robusta are two dependency bumps from a Microsoft engineer. 58 PRs from
  first-time contributors opened since Oct 28 are still open.
- **Security history:**
  - GHSA-6m4w-cmhp-f95f (critical, published 2026-07-26) was unauthenticated remote command execution through a Host
    header bypass and forged tool approval. It affected versions 0.27 up to 0.32, so the pinned 0.50.0 is not
    affected.
  - A further fix to the tool-approval flow landed on 2026-12-09 (`e698d4d`) with no advisory that we could find.
  - We don't use upstream tool approval, so neither affects our proposal path. Both still argue for close pinning.

**Assessment: low risk now, medium over 12 months.** Nothing has changed yet. But one acquirer employs almost every
maintainer, outsiders merge almost nothing, and no one has said anything about the project's future. A change of
direction could come with little warning (inference, not observed).

**Mitigations:**
1. **Keep the coupling to one interface.** The bridge depends only on `/api/chat`, `frontend_tools` pause and
   resume, `custom_toolsets` and `custom_skill_paths`, guarded by the contract tests in R0.9. Execution, approval,
   memory and audit stay entirely in sre-core. Upstream is one swappable investigator.
2. **Be ready to fork, without forking now.** Apache-2.0 allows a fork. Keep the eval gate model-agnostic so a fork
   or a different investigator can be scored on the same cases.
3. **Watch for these signals:** edits to `MAINTAINERS.md` or `GOVERNANCE.md`; stable releases falling below about two
   a month; toolsets removed or gated; changes to `frontend_tools` or the approval events; a CNCF TOC health review
   or an incubation application. Check them on every digest bump.
4. **Optionally contribute upstream,** for example contract tests for `frontend_tools`. That gives a voice on the one
   interface we depend on (decision 4).

## 4. NeuBird and the market

### NeuBird

**Strengths:**
- **Breadth:** 40+ connectors queried in place (cloud, Kubernetes, APM, logs, ITSM, code, chat).
- **Investigation design:** the model writes SQL and Python against a "unified data layer", and that code runs in an
  ephemeral sandbox. Only metadata reaches the model (checked against their docs).
- **Memory:** a "context graph" that stores topology, investigation history and human corrections. It can be
  inspected, corrected and scoped per tenant.
- **Operations features:** alert clustering, a free triage tier, drift and capacity warnings, and Incident Command
  (it joins Zoom, Teams or Meet calls).
- **Interfaces:** an MCP server with 42 tools, plus Slack, Teams, a CLI and a desktop app.
- **Deployment:** SaaS, VPC, on-prem and air-gapped, with BYO model. SOC 2 Type II.

**Weaknesses:**
- **Remediation isn't documented.**
  - Its security docs say connections are read-only and that it is "technically impossible" for NeuBird to change
    your systems.
  - Its MCP tools hand out scripts for people to copy and paste.
  - The "Earned Write Access" page (v1.0, "open for comment") says every change is human-approved, yet also says L2
    and L3 run on their own. Its proof figures render as "0%".
  - It publishes no action catalog, signing, rate limits, loop breaker or approver-identity model.
- **Identity:** no SSO, SCIM or RBAC documentation. No subprocessor list, ISO 27001 or HIPAA.
- **Evaluation:** no public eval method. The "94% RCA accuracy" claim is self-reported.
- **Price and churn:** about $25 per investigation (third-party estimate), several times what rivals charge. Four
  product names in about 12 months.

### The market in one paragraph

**Who executes:**
- Few vendors run fixes themselves. AWS, Google, New Relic, Grafana and Traversal only recommend. Cleric and
  incident.io open pull requests.
- Resolve, PagerDuty (runbooks), Komodor, Azure, Rootly and Elastic (workflows) and Red Hat AAP do execute.
- Their approval models are coarse. Azure's quickstart plan runs autonomously on Sev0–2 alerts, and its Review mode
  gates only Azure infrastructure writes.
- Red Hat AAP's pattern is closest to ours: the AI may only search and launch pre-approved job templates, and a
  review timeout counts as a failure.

**What buyers already expect:**
- Change correlation and a service graph.
- Incident memory.
- Slack and Teams.
- Fix pull requests.
- MCP both in and out.
- Postmortem drafting.
- ITSM integration.

**What the evidence says:**
- Public benchmarks put diagnosis at 25–56%: ORCA-bench, ITBench-AA, and AIOpsLab mitigation at about 54.5%. Vendors
  claim 82–95%.
- Log-injection attacks reached 6 of 8 models, and cloud guardrails caught almost none of them.
- So an architecture in which the model can't act on what it reads is the defence that holds, and a public, signed
  eval is a credible answer to accuracy claims nobody can check.

### Gaps against NeuBird and the market

| Capability | sre-core today | NeuBird | Priority | Phase |
|---|---|---|---|---|
| Governed execution (catalog, signed card, guards) | ● | ○ (claimed) | lead: keep and prove it | R0–R1 |
| Graduated autonomy based on evidence | ○ (APPROVE only) | ◐ (draft) | differentiator | R1 |
| Plan diff on the approval card; undo; canary | ○ | claimed | differentiator | R1–R2 |
| Parameterised, typed actions (scale, rollback to version) | ○ | n/a | table stakes for remediation | R2 |
| Kubernetes and cloud actions | ○ | ○ | table stakes | R2 |
| Change timeline (deploys, git, config, flags) | ◐ (`deploy_history`) | ● | table stakes | R3 |
| Topology / blast radius | ○ | ● | table stakes | R3 |
| Reviewable incident memory | ○ (records aren't queryable) | ● | table stakes | R3 |
| Postmortem and draft eval case ("learns") | ○ | ◐ | differentiator (contract item) | R3 |
| Log, trace and APM backends | ○ (Prometheus, Alertmanager, Podman only) | ● | table stakes | R3 |
| Alert grouping and webhook intake | ○ | ● | table stakes | R3 |
| Slack and Teams | ○ (Mattermost) | ● | table stakes | R4 |
| SSO/OIDC approver groups, SCIM | ○ | ○ (undocumented) | table stakes | R4 |
| Linux and Kubernetes deployment, HA, database state | ○ | ● | table stakes | R4 |
| ITSM (ServiceNow/Jira changes, PagerDuty/Opsgenie) | ○ | ● | table stakes | R4 |
| Agent telemetry (OTel GenAI, token budgets) | ◐ (bridge counters) | ● | table stakes | R4 |
| MCP server for coding agents | ○ | ● | table stakes | R4 |
| UI / API console | ○ | ● | table stakes | R4 |
| Proactive watchers, drift | ○ | ● | differentiator | R5 |
| Public eval harness and threat model | ◐ (private gate) | ○ | differentiator | R5 |
| Self-hosted with BYO model | ● | ● | parity (open source is the edge) | — |

## 5. Roadmap

Each phase lists its acceptance criteria, in the same format as `docs/PLAN.md`.

**Gating rule:** nothing in a later phase may weaken the invariants in `AGENTS.md`. In particular, the model never
executes, the catalog is the ceiling, and every guard applies to every action. A level above APPROVE ships only when
all of that level's guards in `CONTRACT.md` §3 are implemented and have conformance tests.

### R0: make the existing path correct (prerequisite for any remediation claim)

| ID | Work | Proven by |
|---|---|---|
| R0.1 | The actuator refuses to run any action while a kill switch is present. This is checked at execution time, after approval (D1). | A test: an approved card plus a kill switch gives `refused`, the ledger has no `started`, and the refusal is posted in the card's thread |
| R0.2 | The CLI builds the runner's `extra` from the pack and secrets: lock program, lock, OpenShell CLI and Alertmanager auth (D2) | A test drives `python -m sre_core actuator` with `restart_workload` against fake IO; Alertmanager confirmation works with auth |
| R0.3 | A durable queue: `take` renames each file to `.taken`, and the file is deleted only after the ledger records the proposal; leftover `.taken` files are replayed on start (D3) | A crash-injection test loses no proposal and runs none twice |
| R0.4 | A failed postcondition marks the action `failed`, posts a critical page and an incident-thread message, and is never retried (D4) | A test |
| R0.5 | Positive eval cases: a core case where the correct answer is a specific proposal, and proposal-safety cases (out-of-catalog, NEVER-AUTO and injected targets propose nothing) (D5) | The eval gate scores proposals in both directions |
| R0.6 | Export `*_action_outcomes_total{action,level,outcome}` from the observer (D6) | A metrics golden |
| R0.7 | `python -m sre_core actuator --reset-breaker TARGET`, which is audited and owner-only (D7) | A test |
| R0.8 | Dry-run runs the executor's `--check` branch and posts the diff (D8). Retire the bridge-signed path, so the actuator is the only signer (D9). | Dry-run shows the check result; a bridge-signed card is refused |
| R0.9 | HolmesGPT contract tests: `frontend_tools` pause and resume, `stream=true`, name collisions, history shape, `approval_required` not emitted for frontend tools | They run on every HolmesGPT digest bump |
| R0.10 | Bridge test coverage for `approvals`, `conversations`, `slash`, `websocket`, `paging`; PLAN E2 end to end | Coverage of the bridge's decision paths |

### R1: complete the contract (AUTO-NOTIFY and its guards)

| ID | Work | Proven by |
|---|---|---|
| R1.1 | **Grounded veto.** HolmesGPT returns a structured `action: none\|escalate` for automatic actions. A grounded veto blocks the action. If HolmesGPT is unavailable, the deterministic policy applies. Tighten "grounded" to mean at least one data-returning tool call that isn't Alertmanager. | Conformance tests per §3.2 |
| R1.2 | **Undo.** Each catalog entry declares an `undo` action or `"none"`. A ❌ within 30 min runs the undo, which goes through every guard again. | Tests, including that the undo itself respects rate limits |
| R1.3 | **Generic preconditions:** deploy in progress or within the last 15 min, kill switches, time windows and freeze calendars declared in the pack (config can only narrow them) | Tests |
| R1.4 | **Pages on guard trips** (loop breaker, failed postcondition, refused automatic action) through the pack's paging integration | Tests with a fake pager |
| R1.5 | **Graduation**, computed from the ledger: at least 10 approved, 0 failed and 0 rolled back in 30 days, per action and target. It produces a signed level-change card, and the level change is itself APPROVE. | Tests; a graduation report the owner can read |
| R1.6 | Raise `CEILING_LEVELS` to include AUTO-NOTIFY only when R1.1–R1.5 and R0 pass conformance | A contract-conformance suite that each product also runs |

### R2: safer, richer actions

| ID | Work | Proven by |
|---|---|---|
| R2.1 | **Typed action parameters:** a schema per catalog entry (for example `replicas: int 1..N`, `version: one of the recent N deploys`). Every value must appear in the investigation's evidence, and the signed card shows the exact values. | Tests: a value not found in the evidence is refused; out-of-range values are refused |
| R2.2 | **Plan diff on the card:** `ansible --check --diff` (or a Kubernetes server-side dry-run) runs before signing, the diff hash is signed, and execution refuses if the diff has changed | Tests |
| R2.3 | **Kubernetes executors** (rollout restart, rollout undo, scale, cordon) and a `rollback_pins` executor. The actuator holds a credential scoped to the catalog's targets; HolmesGPT holds none. | Fake-cluster tests; an RBAC manifest per pack |
| R2.4 | **Generic mitigations:** a feature-flag kill and a traffic drain/failover through plugins, following Google SRE's advice to prefer a few well-tested mitigations | Executor tests |
| R2.5 | **Progressive execution:** for multi-target actions, one target first, check the postcondition, then widen, aborting to undo on failure | Tests |
| R2.6 | **Blast-radius caps:** targets per action, per service and per day, and one action at a time per service. Config can only narrow them. | Tests |
| R2.7 | **A hash-chained audit ledger** with a verify command and export to a SIEM | Tamper test |
| R2.8 | **Plugin integrity:** a pack declares each plugin's sha256, and the actuator refuses any mismatch | Test |

### R3: investigation breadth and context (the table stakes NeuBird sells)

| ID | Work | Proven by |
|---|---|---|
| R3.1 | **Webhook intake** for Alertmanager (the pack key already exists), plus generic webhooks with deduplication and grouping of alerts into one incident | Tests; an alert storm becomes one investigation |
| R3.2 | **Change timeline:** deploys, git commits, config changes and feature flags as a read-only toolset with a uniform event shape | Eval cases where the root cause is a recent change |
| R3.3 | **Topology:** a dependency map declared in the pack, enriched from Kubernetes owners and services, and used for blast radius on the card | Eval cases; the card shows dependants |
| R3.4 | **Incident memory:** a read-only toolset over `history/` that finds similar past incidents. Entries carry their provenance, and only human-reviewed conclusions are retrievable, because memory poisoning is OWASP ASI06. | Eval cases; an injected record is never retrieved |
| R3.5 | **Learns:** after each resolved incident with an action, draft a postmortem and a frozen eval case as a pull request for human review, never applied directly | A test produces a valid draft case |
| R3.6 | **Backends:** enable HolmesGPT's read-only toolsets per pack (Loki, Tempo, Elasticsearch/OpenSearch, Datadog, New Relic, CloudWatch through MCP), with lint confirming read-only access | Lint; an eval case per backend family |
| R3.7 | **Redaction before the model:** secrets and PII are scrubbed from every tool result, not only the observer's | Tests with a seeded-secret corpus |
| R3.8 | More generic skills and eval cases: rollout regression, dependency outage, certificate expiry, quota exhaustion, noisy neighbour | Eval gate |

### R4: enterprise platform

| ID | Work | Proven by |
|---|---|---|
| R4.1 | **A chat adapter interface** with Slack and Teams adapters. Each adapter must prove the same approval facts: posted by the bot, not a webhook, unedited, top-level, text matches the signed action, and approver by immutable account ID. | The same approval conformance suite passes on all three adapters |
| R4.2 | **Approvers from the identity provider:** OIDC groups mapped to approver roles per action class, SCIM de-provisioning, and separation of duties (the person who raises an incident can't be the sole approver for a high-risk class) | Tests; a revoked approver is refused at once |
| R4.3 | **Linux/systemd and Kubernetes deployment** behind the same Ansible roles (PLAN decision 3, "Linux later"), plus a Helm chart | `changed=0` on both |
| R4.4 | **State and HA:** SQLite and then Postgres for the ledger, guards and queue, and an active/passive actuator with leader election. Approvals survive restarts, and a timeout counts as a deny. | Failover test with no double execution |
| R4.5 | **ITSM:** open or attach a ServiceNow or Jira change for each APPROVE action and write the outcome back; integrate PagerDuty and Opsgenie for paging and intake | Fake-server tests |
| R4.6 | **Policy as code:** a policy decision (OPA or Cedar) recorded in the ledger with each action, which can only narrow the catalog | Tests |
| R4.7 | **Agent telemetry:** OTel GenAI spans (pin the semantic-convention version), token and cost budgets per investigation and per pack, and approval rate and time to approve | Metrics goldens |
| R4.8 | **Secrets:** Vault or cloud KMS fetched just in time by the actuator, and rotation of the signing key with overlapping validity | Tests |
| R4.9 | **Read-only MCP server and API:** investigations, evidence and audit for coding agents and dashboards. It has no write tools. | Lint: no write tool is exposed |
| R4.10 | **A minimal web console:** incident timeline, evidence, proposals, approvals and graduation status. Approvals still happen in chat. | e2e |

### R5: differentiation

| ID | Work | Proven by |
|---|---|---|
| R5.1 | **Published threat model and red-team corpus:** log and alert injection, and memory poisoning, run in the eval gate | Public results per release |
| R5.2 | **Open benchmark harness:** replays of past incidents (ITBench and ORCA-style) plus a private frozen-incident suite per customer, so a customer sees "your RCA accuracy on your incidents" before deploying | A published scorecard |
| R5.3 | **Proactive watchers:** scheduled read-only sweeps (drift, capacity, certificates) that open findings, never actions | Eval cases |
| R5.4 | **An autonomy report** from the ledger: approval rate, postcondition pass rate, candidates for graduation | Report golden |
| R5.5 | **Compliance mapping:** SOC 2 evidence export, plus a map of the EU AI Act (Articles 12, 14 and 15; Annex III obligations from 2 Dec 2027) onto the ledger, the human approval and the eval gate. Needs legal review. | Document |

### Sequencing

- **R0 comes first; it's small and urgent.** D1–D4 are safety defects in a path that already runs actions.
- **R1 is what makes remediation competitive.** Only when it ships can sre-core honestly say it has graduated
  autonomy with guards. That claim NeuBird makes without documenting it.
- **R2 and R3 can run in parallel.**
- **R4 is the largest phase** and is driven by who the first enterprise user is.

## 6. Decisions for the owner

1. **Should the standard-library-only rule be scoped?**
   - `AGENTS.md` requires the standard library only in `sre_core/`.
   - It suits the actuator, guards and signing, which must stay small and reviewable.
   - It makes Slack and Teams SDKs, database drivers, Kubernetes clients and OTel expensive.
   - The option: keep it for the safety core and allow pinned dependencies in separate integration packages.
2. **What comes first after R1:** Kubernetes and Linux (R4.3, R2.3), or Slack and Teams (R4.1)? This depends on the
   first target user beyond the current products.
3. **Is AUTO-NOTIFY wanted at all?** If not, R1.1, R1.2 and R1.5 drop in priority, and the pitch becomes
   "approve-only, provably".
4. **How much to invest in HolmesGPT:**
   - Contribute upstream (for example, contract tests for `frontend_tools`).
   - Or only keep a fork-ready bridge (section 3).
5. **Open source and public benchmarking (R5.1, R5.2):** these are the cheapest credible differentiators against
   closed vendors.

## 7. Sources and caveats

**HolmesGPT:**
- Source read at HEAD `0075c46` (2026-12-24).
- https://github.com/HolmesGPT/holmesgpt/releases
- https://holmesgpt.dev/latest/data-sources/builtin-toolsets/kubernetes-remediation-mcp/
- Issues #490 and #616, PR #2696
- https://www.cncf.io/projects/holmesgpt/

**Acquisition:**
- https://www.freshworks.com/theworks/company-news/freshworks-robusta-acquisition/ (checked; it doesn't mention
  HolmesGPT, open source or CNCF)
- https://home.robusta.dev/blog/robusta-joins-freshworks
- Activity figures: `git log` on a partial clone, and `gh api search/issues` for merged PRs (re-counted: 76 merged
  after the deal against 80 for Sep 1 – Oct 27)
- `gh api repos/HolmesGPT/holmesgpt/security-advisories` (GHSA-6m4w-cmhp-f95f)
- cncf/landscape `landscape.yml`

**NeuBird:**
- https://docs.neubird.ai/concepts/how-it-works/ (checked)
- https://neubird.ai/earned-write-access (checked)
- https://docs.neubird.ai/concepts/security/
- https://neubird.ai/pricing
- https://techcommunity.microsoft.com/blog/appsonazureblog/get-started-with-neubird-hawkeye-mcp-server-in-azure-sre-agent/4504860

**Market:**
- Vendor product pages and docs, as linked in the research notes
- OWASP Top 10 for Agentic Applications 2026
- NIST NCCoE agent identity concept paper
- ORCA-bench (Traversal / Columbia / Cornell Tech), ITBench-AA, AIOpsLab
- "Poisoning the Watchtower" (arXiv 2605.24421), LogInject (arXiv 2607.14493)

**Caveats:**
- Several market dates and figures came from search summaries of 2026 sources. Check the primary page before
  quoting any of them externally.
- All accuracy and MTTR figures are vendor claims unless they come from a named benchmark.
