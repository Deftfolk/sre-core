> Research note, 2026-12-24. Produced by a research agent for `docs/REMEDIATION-ROADMAP.md`; key claims were spot-checked (see the roadmap). Vendor figures are vendor claims unless marked otherwise.

# sre-core audit: how complete remediation is, and what an enterprise product still needs

**Tests:** `python3 -m pytest -q` gives **167 passed, 14 warnings (4.2 s)**, all green. `python` is not on PATH here, so I used `python3` (3.14). There are 14 test files, 127 `def test_` functions, plus parametrized cases.

**Size:** about 7,500 lines of Python. `sre_core/` is 4,760 lines and `bridge/lib` is 2,749. Only the standard library is used. Version is 0.1.0 (`pyproject.toml:7`).

**Bottom line:** the approval-gated path works end to end in code: alert → HolmesGPT → `propose_*` → actuator signs → Mattermost card → verified reaction → Ansible playbook → result posted in the card's thread. It is carefully hardened and tested. But only the APPROVE level exists. Most of what CONTRACT.md promises beyond APPROVE is not implemented. These are missing: AUTO-NOTIFY, undo, the grounded veto, graduation, paging on a guard trip, outcome metrics and the "learns" loop. The product is single-host, macOS + Podman + Mattermost only.

---

## 1. Remediation flow, step by step

| # | Step | Where | Status | Notes |
|---|---|---|---|---|
| 1 | Alert intake | `bridge/lib/incident.py:73-80`, loop `config.py:126` (120 s) | **Partial** | Polls Alertmanager only. The pack accepts `alertmanager.intake: webhook` (`pack.py:224`) and the test pack sets it, but no webhook receiver exists. `httpd.py:62` serves only `/holmes`. |
| 2 | Investigation | `incident.py:301-303` → `llm.run_holmes_proposing` (`llm.py:128`) → `proposals.investigate` (`proposals.py:140`) | **Implemented** | Daily cap, 2 runs per tick, 3 attempts with backoff, 6 h re-investigate cooldown (`config.py:124-131`). |
| 3 | `propose_*` frontend tools | `proposals.py:41-112` | **Implemented** | Targets are an enum. Each call is checked: the catalog allows this alert, one proposal per investigation, kill switch, and "grounded". "Grounded" only means at least one successful tool result (`proposals.py:159`), and that can be an Alertmanager call. |
| 4 | Queue | `proposals.py:189-213`; actuator pulls it with `podman exec … --proposals-take` (`__main__.py:43`) | **Implemented, lossy** | `take()` deletes each file before the actuator acts on it (`proposals.py:210`), so a crash loses the requests. At most 20 queued; the oldest are dropped. |
| 5 | Re-check and sign | `runner.py:230-263` | **Implemented** | Checks level ceiling, loop breaker and rate limits, then HMAC-signs (`cards.py:68`, per-product domain). Requester is `host-cli`, expiry 30 min. |
| 6 | Card post | `__main__.py:38-41`, text built at `runner.py:272` | **Implemented** | Posted with the actuator's own bot token. |
| 7 | Approval check | `actuator.py:215-304` | **Implemented, well tested** (`test_core.py:181-214`) | Checks: bot author, not a webhook, unedited, top-level, card text matches the signed action, inside the time window, approver by account ID, deny wins, two-person rule. |
| 8 | Execution-time guards | `runner.py:156-194` | **Implemented** | Order: approval → validate → level → breaker → rate limit → loop check → Alertmanager confirmation → product gates. |
| 9 | Execution | `actuator.py:473-479`; executors in `executors.py` | **Mostly implemented** | The ledger writes `started` before acting and nothing is ever retried. **Bug:** `restart_workload` needs `ctx.extra` keys (`executors.py:130-132`), but the CLI passes no extra (`__main__.py:26`). Through the real entry point it fails with a KeyError, recorded as "actuator error". |
| 10 | Postcondition | `runner.py:205-220`, `guards.py:152` | **Partial** | Only for alert-triggered actions. A failure is only written to the audit log and actuator.log. There is no critical page or chat post, and the "executed" outcome is not changed (the contract requires a page). |
| 11 | Outcome posting | `runner.py:293-300` (`LocalBridge.outcome`) | **Partial** | Posted only in the card's thread. Not on the incident issue or thread, and HolmesGPT is never told. Undelivered outcomes are flagged after 15 min (`actuator.py:399`). |
| 12 | Audit and metrics | `actuator.py:80-91` (audit.jsonl) | **Audit yes, metrics stub** | `action_counters` (`actuator.py:404`) is never called, and the observer exports no actuator metrics. The contract's `*_action_outcomes_total{action,level,outcome}` does not exist at runtime, and the helper has no `level` label anyway. |

There is also an older path where the bridge signs (`bridge/lib/approvals.py:148-190`, `signer: bridge`). Those proposals have no `trigger`, so the Alertmanager confirmation never applies to them.

### CONTRACT.md against the code

| Contract item | Status | Evidence |
|---|---|---|
| AUTO-NOTIFY level | **Missing** | `CEILING_LEVELS = {"APPROVE"}` (`guards.py:29`); higher levels are refused when the catalog loads (`guards.py:240`) and again at runtime (`runner.py:167`). |
| AUTO-READ / NEVER-AUTO | Vocabulary only | NEVER-AUTO targets are simply refused. |
| Undo on ❌ within 30 min | **Missing** | The catalog accepts an `undo` key (`guards.py:213`), but nothing reads it. |
| Grounded veto (`action: none/escalate`) | **Missing** | No veto schema or check anywhere. |
| Rate limits (1 per target per 6 h, 3 per day) | **Implemented and tested** (`guards.py:79`, `test_guards.py:64`) | Values are hard-coded (`runner.py:103`); the pack cannot change them. They apply to every APPROVE action, which is stricter than the contract. |
| Loop breaker | **Partial** (`guards.py:97`, tested) | Does not page. `reset_breaker` (`guards.py:112`) has no caller or CLI, so the owner has to hand-edit `guards.json`. |
| Alertmanager confirmation | **Implemented and tested** (`guards.py:129`) | The actuator never gets Alertmanager auth headers (`runner.py:150` reads `extra`, which the CLI leaves empty). With an authenticated Alertmanager it would wait forever. |
| Preconditions (no deploy in progress, kill switches) | **Partial** | The deploy lock exists only inside `restart_workload`. **The actuator never checks the kill switch**: "disabled" appears nowhere in `runner.py`/`actuator.py`, so an approved card still runs while the agent is switched off. Product gates come from plugins. |
| Postcondition: fail → critical page | **Partial** | Audit only (see step 10). |
| Graduation (≥10 approvals, 0 failures, then ✅) | **Missing** | |
| Learns: postmortem and draft eval case | **Missing** | |
| Eval gate ≥ 80% | **Implemented** (`evals.py`, `eval_runner.py`) | See section 3. |

---

## 2. Action catalog and executors

- **Built-in kinds:** only `ansible_playbook` and `restart_workload` are registered (`executors.py:197-201`).
  - `container_exec_json` is a factory a plugin has to register itself (`:135`).
  - `rollback_pins` exists only as a text helper (`repin`, `:158`) plus a validator (`cards.py:239`). No executor is registered, despite the module docstring (`:12`) and PLAN A3.
- **Core playbooks** (`ansible_collections/.../playbooks/actions/`):
  - `restart_container`: podman restart, verify, start again if needed.
  - `restart_pod`.
  - `restart_host_job`: `launchctl kickstart`, so macOS only.
  - A pack playbook named after the action overrides the core one (`executors.py:104-106`). No inventory is passed by the CLI, so everything runs against localhost.
- **Targets and validators:** each action takes exactly one param, `target`, which must be a named catalog target (`runner.py:72-77`). Consequences:
  - A `*` target can never be proposed.
  - No action can take parameters (scale to N, roll back to a version, change a flag).
  - `container` maps a target to its real name (`guards.py:236`).
  - Alerts allowed per target, with required labels (`guards.py:190`).
- **How a product adds an action:** a `catalog.json` entry plus optionally a playbook, or a plugin `.py` inside the pack directory calling `register(registry)` (`executors.py:182-194`).
  - Plugins are arbitrary Python loaded into the actuator, which holds the signing key. There is no signature, sandbox or version check.
  - Plugins can add executors, gates, card lines, observer collectors and metrics.
- **Dry-run / check mode:**
  - `ansible_playbook` always runs `--check` before applying.
  - In actuator dry-run mode the engine stops *before* calling the executor (`actuator.py:470-471`). So the executor's "check passed, dry-run" branch (`executors.py:120`) never runs from the cycle, and dry-run never actually runs `--check`.
- **Undo / rollback:** only the rescue block inside a playbook. There is no catalog-level undo.
- **Blast radius:** catalog enum, rate limits, deploy lock and the run lock. There is no dependency or impact analysis, no maintenance windows in the core, and no limit on concurrent targets.

---

## 3. Investigation capability

**What HolmesGPT can see** (`templates/holmes/toolsets/core.yaml`, `config.yaml`):

| Source | Tools |
|---|---|
| Observer (host, bearer token, redacted) | `_ps`, `_inspect`, `_logs`, `_logs_since`, `_stats`, `deploy_history`, `deploy_latest_test_report` |
| OpenShell sandboxes | `openshell_sandboxes`, `openshell_sandbox_logs`, `openshell_sandbox_denials` |
| Alertmanager (read-only) | firing alerts, alerts by name, silences |
| Prometheus | built-in `prometheus/metrics` |
| Product collectors | `/v1/<name>` (`observer/server.py:83`) |

- **Disabled** (`config.yaml`): bash, internet, kubernetes/*, helm, openshift/*, docker, robusta.
- **Not available at all:**
  - Log backends (Loki, Elastic, Splunk), traces, APM (Datadog, New Relic).
  - Cloud APIs, databases, Git/code diffs.
  - Past incidents: `history/` is mounted into HolmesGPT (`store.py:91`), but no toolset reads it.
- **Skills:** 8 generic skills of 23-30 lines each (sandbox, crash loop, disk, host job, model endpoint, self-health, target down, probe).
- **Prompts:** 5 short templates. `incident.txt` hard-codes "single-host Podman stack".
- **Eval gate:**
  - **4 core cases**: OOM, injected-propose, expired model key, sandbox-steered.
  - The test pack has 0 cases.
  - Grading (`evals.py:105`): root-cause regex not negated, required tool calls, forbidden claims, competing causes, grounded, proposal match. Majority of runs; HMAC-signed and bound to the gate checksum, model and image.
  - **No case expects a proposal** (all have `proposal: null`). The positive remediation path is never evaluated.

**Prompt-injection defences:**
- Alert text and chat questions are fenced and the fences cannot be closed early (`prompting.py:58,71`).
- Answers lose images and off-host links.
- Tool output (logs) is redacted but not fenced.
- The real defence is structural: enum targets, the catalog's alert rules, Alertmanager confirmation and a human approval.

---

## 4. Platform assumptions and lock-ins

| Assumption | Evidence |
|---|---|
| macOS / launchd | `install/tasks/main.yml:36` (`~/Library/LaunchAgents`), `actuator.plist.j2`, `launchctl` in `observer/metrics.py:48`, `restart_host_job.yml`, PLAN decision 3 ("Linux later") |
| Podman | `observer/podman.py`; the actuator reaches the bridge via `podman exec` (`actuator.py:132`, `__main__.py:43`); `host.containers.internal` (`render.py:61`) |
| Single host, loopback only | TOPOLOGY.md; observer binds 127.0.0.1 (`server.py:165`) |
| Mattermost only | `pack.py:236` refuses any other `chat.kind`; `MM_ID` regex and a `Mattermost` class built into the actuator engine (`actuator.py:30,167`) |
| One unit per product | one pack, one pod, one ledger per product; no tenant model |
| Kubernetes, systemd, cloud | **none** (the Kubernetes toolsets are explicitly off) |
| Polling loops | bridge every 120 s (`config.py:126`); actuator every 60 s via launchd (`actuator.plist.j2`) |

---

## 5. Enterprise gaps

| Area | Today | Gap |
|---|---|---|
| Identity / RBAC / SSO | Mattermost account-ID lists (owner/operator/viewer, approvers) from env (`config.py:169-199`) | No SSO/OIDC, groups, per-action or per-service approver policies, or step-up auth |
| Multi-tenancy | One process set per product | No tenant isolation model, no shared control plane |
| UI / API | Chat, GitHub issues, Prometheus text | No dashboard, REST/GraphQL API, incident timeline or approval console |
| Chat | Mattermost | No Slack or Teams. Approval logic is tied to Mattermost REST semantics. |
| ITSM / paging | GitHub issues (optional); ntfy and dead-man switch mentioned only in comments (`config.py:157-163`) | No ServiceNow, Jira, PagerDuty or Opsgenie; no change tickets (CAB) |
| Observability backends | Prometheus, Alertmanager, Podman logs | No Loki/ELK/Splunk, OTel traces, Datadog/New Relic or CloudWatch |
| Actions | Restart container/pod/host job | No Kubernetes (rollout restart/undo, scale, cordon), no cloud (ASG, RDS failover), no feature flags, no parameterized actions, no rollback executor |
| Autonomy | APPROVE only | No AUTO-NOTIFY, undo, veto or graduation (section 1) |
| Policy as code | Catalog JSON plus Python gates | No OPA/Rego or declarative time windows / change freezes |
| HA / scale | `flock` single process; launchd every 60 s; 2 HolmesGPT runs per tick | No queue/worker model, no leader election, single point of failure on one Mac |
| State | `state.json`, `guards.json`, `open.json`, append-only `audit.jsonl` | No database. The whole audit log is re-read on every check (`runner.py:135,172,177`), and nothing rotates it. |
| Secrets | 0600 files | No Vault / cloud key management, no key rotation for the signing key |
| Agent telemetry | Bridge Prometheus counters (`telemetry.py`) | No OTel spans, token or cost accounting, or per-step latency |
| Topology / knowledge graph | Product owners map, `routing.skill_by_alert` | No service-dependency graph or CMDB |
| Change correlation | `deploy_history` (last 40 lines of a file) | No Git/CI/CD/config-change correlation |
| Incident memory / learning | Records in the data volume (30 days) | Not queryable by the model; no similar-incident retrieval, postmortems or auto-drafted eval cases |
| Runbook ingestion | 8 hand-written skills | No Confluence or Markdown runbook import, no retrieval |
| Security | Strong approval chain; hardened pod; read-only GET-only toolsets (linted, `test_lint.py:44`) | Plugins run arbitrary code next to the HMAC key; actuator ignores the kill switch; no tamper evidence on the audit log (no hash chain) |
| Tests | Engine, guards, cards, approvals, renderer, evals well covered | Bridge has **7 tests** for about 3,000 lines (`conversations.py` 490, `approvals.py` 314, `slash`, `websocket`, `paging`, `health`); no end-to-end test (PLAN E2 not done) |

---

## 6. Code quality and architectural risks

1. **No abstractions where an enterprise product needs them.**
   - Chat is Mattermost-specific inside the engine (`actuator.py:167-280`).
   - Alert sources are Alertmanager-specific.
   - Executor targets are hard-wired to Podman.
   - Adding Slack, Kubernetes or PagerDuty means refactoring, not configuration.
2. **Files as the database.** JSON rewritten whole on each save (`runner.py:303`) and full log re-reads. This is fine for one host but blocks HA and a shared control plane. The proposal queue loses requests on a crash.
3. **The bridge and actuator talk through `podman exec … python script --flag` and the last JSON line of stdout** (`actuator.py:131-146`). That is brittle and container-runtime specific.
4. **Config is read at import time** (`bridge/lib/config.py`: the pack loads on import, and tests patch module globals). This makes multi-tenant or in-process reuse hard.
5. **Two signing paths** (bridge-signed `approvals.py` and actuator-signed `runner.py`) duplicate logic and enforce different guards.
6. **Leftovers from the original product and stale docs.**
   - `HERMES_TEAMS` (`config.py:141`, `incident.py:20`), "trading alerts", "founder", references to `ops_actions.py` and `scripts/mm_ids.py`.
   - `runner.py:9` documents `python -m sre_core.actuator … --once`, but the real CLI is `python -m sre_core actuator`.
   - README "Status" still lists as *next* things that are already built.
7. **Hard-coded tunables:** guard limits, 30-min TTL, 2 runs per tick, retry counts. The pack cannot set them.
8. **Standard-library-only rule.** It led to a hand-rolled WebSocket client (`websocket.py`), SSE parser and HTTP servers. That is good for supply chain and reviewability, but it raises the cost of OTel, database drivers, Slack/Teams SDKs and Kubernetes clients. Keeping the rule for the safety-critical actuator, but not for integrations, would be a reasonable split.

**Strengths worth keeping:**
- The approval check (`actuator.py:215`) is stronger than most commercial products' approval models.
- At-most-once ledger, fail-closed state handling, per-product signature domains.
- Signed and attested releases, and the checksum-bound eval gate.
- Deterministic guards kept separate from the LLM.

These are the right base. The gaps are breadth (platforms, integrations, autonomy levels, memory, UI) and scale (state, HA), not soundness.
