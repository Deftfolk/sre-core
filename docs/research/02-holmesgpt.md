> Research note, 2026-12-24. Produced by a research agent for `docs/REMEDIATION-ROADMAP.md`; key claims were spot-checked (see the roadmap). Vendor figures are vendor claims unless marked otherwise.

## HolmesGPT research report (as of 2026-12-24)

I read the source from a fresh shallow clone (HEAD `0075c46`, 2026-12-24). The repo is now `github.com/HolmesGPT/holmesgpt`; the old robusta-dev URL redirects there. Other sources were GitHub releases (`gh release list/view`), the Docker Hub tags API and web search.

**Our pinned digest is the latest release.** `sha256:4003351d…5a9a` is tag **0.50.0**, which is also `latest`, released 2026-12-19. I matched it in the Docker Hub tags API.

---

### 1. Releases and history (last ~12 months)

There are about 50 releases since 0.18.0 (2025-12-26). Minor versions ship roughly every 1–3 weeks, with `-alpha` pre-releases. Highlights by version (release tags):

- **0.22.0 (2026-03-18):**
  - **Breaking:** `/api/investigate` removed and merged into `/api/chat` (PR #1688). The structured "sections" investigation output was removed with it. `FEATURES.md` is stale and still describes it.
  - Cached-token tracking.
  - HTTP toolset gained digest auth and mTLS.
- **0.23.0:** new CLI; Docker Compose install; multiple New Relic accounts; images in MCP results.
- **0.24.0 (2026-04-05):** **frontend tool execution** (pause/noop); refactored toolset enabling; "Robusta SaaS" renamed "Robusta Enterprise".
- **0.25.0:** OAuth MCP servers; Crossplane toolset.
- **0.26.0 (2026-04-28):** **Skills** (`SKILL.md`) replace runbooks.
  - **Breaking:** `custom_runbook_catalogs` and `catalog.json` are no longer supported; use `custom_skill_paths` (`docs/reference/skills.md`).
  - VictoriaLogs toolset.
- **0.27.0:**
  - Optional API-key auth on all endpoints.
  - The conversation worker (async, Supabase/Robusta-backed) is now on by default.
  - Tool arguments can be edited before execution.
  - Fix: no empty user message on tool-approval resume.
  - Frontend tools injected into the worker; GitHub Copilot provider.
- **0.29–0.31:**
  - Skills from Helm; usage tracking (HolmesUsageEvents).
  - Robusta Platform MCP; multi-instance Elasticsearch/Grafana; tool-safety docs.
- **0.32.0:**
  - Multi-instance toolsets.
  - `llm_summarize` transformer marked **legacy / not recommended**.
  - Fixed an auth bypass via spoofed Host header (CVE-2026-48710).
- **0.33.0:** cross-cluster remote tool execution via Robusta relay; per-request tracing.
- **0.34.0:**
  - Admin reload API.
  - Operator event-driven triggers.
  - **Signed approval tickets (JWT)**.
  - Kubernetes Remediation MCP split into approval-based tools.
  - **Removed `Tool._is_restricted()`.** The old `restricted_tools` key is now ignored with a warning; use `approval_required_tools` (`holmes/core/tools.py:945-960`).
- **0.36.0:**
  - Alpine base image; `/api/info`; in-app TLS.
  - KRR resource recommendations removed.
- **0.37.0:** **Langfuse** through OpenTelemetry; JSON logs.
- **0.38.0:** system prompt and tool descriptions cut ~50–60%; remote tool-call approval workflows.
- **0.40.0 (security release):**
  - Command injection fixed in kubernetes, aks and other toolsets; SSRF fixed in internet/http/connectivity toolsets.
  - Bash now validates arguments and redirections; signed bash session-approval prefixes.
  - Personal skills; oversized error results spill to file.
- **0.41.0:** git-synced `skill_repos` with live refresh.
- **0.42.0:** `namespaceScopedRBAC`; MCP `structuredContent`; GPU diagnostics in the remediation MCP.
- **0.43.0:**
  - **kube-lineage removed** and **kubectl-run toolset removed**.
  - Prompt now constrains impact claims to observed evidence.
  - Shell metacharacters rejected in propagated headers.
- **0.44.0:** per-user Dex auth for the K8s MCP; oversized history summarised in chunks; namespace/label selectors on k8s query tools.
- **0.45.0:** multi-tenant Prometheus (Mimir `X-Scope-OrgID`).
- **0.46.0:**
  - `follow_up_actions` **removed** from the chat API.
  - MCP `allowed_tools`; LLM 429/503 retried with backoff; webhook alert destination.
- **0.47.0:** K8s MCP can run in-pod; evals tagged by model tier.
- **0.49.0 (2026-11-30):** **HTTP API requires an API key by default** in Helm installs (Secret `<release>-holmes-api-auth`).
- **0.50.0 (2026-12-19):**
  - **`ENABLE_CHAT_API_TOOL_APPROVAL` (default `false`).** When false, `enable_tool_approval`, `tool_decisions` and `user_id` are silently dropped and approval-requiring tools become errors fed back to the LLM (`server.py:595-598`, `docs/reference/environment-variables.md`).
  - Ingress **NetworkPolicy enabled by default** in the chart (`helm/holmes/values.yaml:142`).
  - MCP addons config moved to `mcpAddons.auth`; the old key fails to render.

**What this means for our usage:**
- **`frontend_tools` pause mode is not gated by the new 0.50 flag.** `inject_frontend_tools` runs either way, and `frontend_tool_results` resume still works (`server.py:650-689`).
- **Pause mode requires `stream=true`** (otherwise HTTP 400), and frontend tool names must not collide with built-in tools (also HTTP 400).
- **`custom_toolsets` and `custom_skill_paths` are still supported** (`holmes/config.py:149-160`).
- The Operator is still labelled **alpha** (`docs/operator/index.md`).

### 2. Remediation upstream

**HolmesGPT itself is read-only by default.** `docs/why-holmesgpt.md` says writes are "opt-in". Write paths today:

- **Kubernetes Remediation MCP** (`docs/data-sources/builtin-toolsets/kubernetes-remediation-mcp.md`; image `kubernetes-remediation-mcp:1.6.0`; source in `github.com/robusta-dev/holmes-mcp-integrations/servers/kubernetes-remediation`).
  - **Auto-approved diagnostic tools:** `read_file_from_container`, `run_preapproved_kubectl_exec_command` (binary and argv allowlists), `run_preapproved_diagnostic_image` (netshoot/busybox/curl with a target policy against SSRF and metadata access), `run_gpu_node_diagnostics`.
  - **One approval-gated catch-all:** `run_kubectl_command` (edit, patch, delete, scale, rollout, drain, …), wired as `approval_required_tools: ["run_kubectl_command"]`.
  - Comes with a scoped ClusterRole (no secrets) and a bearer token.
  - **The docs themselves warn:** "The approval is enforced by Holmes, not by the server". Anyone holding the token can mutate without approval.
- **Generic approval mechanism:**
  - Any toolset (including custom YAML and MCP) can set `approval_required_tools` (patterns, `*`) (`holmes/core/tools.py:850`).
  - A tool can also implement `requires_approval()`; bash does this for commands not on the allowlist.
  - Over `/api/chat`, the stream emits `approval_required` with `pending_approvals`, and the client replies with `tool_decisions`.
  - Approvals are JWTs signed with `HOLMES_APPROVAL_SIGNING_KEY`. Without it, an ephemeral key is used and approvals die on restart.
  - Server mode needs `ENABLE_CHAT_API_TOOL_APPROVAL=true` since 0.50.
  - The CLI uses interactive prompts (`--bash-always-deny`, `--bash-always-allow`).
- **Bash toolset controls** (`docs/data-sources/builtin-toolsets/bash.md`):
  - `builtin_allowlist` none/core/extended, plus `allow`/`deny` prefix lists and a hard block list.
  - Approved prefixes are saved to `~/.holmes/bash_approved_prefixes.yaml`.
  - The docs admit prefix matching cannot stop dangerous flags such as `curl -o`.
- **Other safety controls:**
  - Read-only service-account guide; `namespaceScopedRBAC`.
  - `ulimit -v` memory caps (`TOOL_MEMORY_LIMIT_MB`).
  - NetworkPolicies; MCP `allowed_tools`.
  - Transformers exist, but they are for output, not safety.
- **Upstream's recommended remediation paths:**
  1. The remediation MCP with human approval in the Robusta UI or Slack.
  2. GitOps: connect GitHub/GitLab MCP so Holmes "can open PRs to fix the problems it finds" (`docs/operator/index.md`; issue #489 closed as done).
  3. Skills carry a "Recommended Remediation Steps" section, which is text only.
- **Roadmap:**
  - Issue #490 (click-to-fix) and issue #616 (bash with permission) were both closed as stale on 2026-12-22. #616 explicitly left open whether remote workflows need "a separate, auditable approval broker".
  - PR #2696 (ROB-1671) runs approval-gated tools remotely after verified approval. It noted that ROB-677 remote bash approval "never actually worked end to end".
  - There is no published remediation roadmap. The approval UX lives mostly in Robusta's SaaS UI and Slack.

### 3. Built-in toolsets (`docs/data-sources/builtin-toolsets/`, `holmes/plugins/toolsets/`)

- **Cloud:** AWS (MCP, now the hosted AWS MCP Server), Azure (MCP), GCP (MCP), AKS, AKS Node Health.
- **Observability:**
  - Prometheus (multi-tenant Mimir), VictoriaMetrics, Grafana Dashboards, Grafana MCP, Loki, Tempo.
  - Datadog, New Relic (multi-account), Coralogix logs, Elasticsearch/OpenSearch (multi-instance).
  - Splunk (MCP), Sentry (MCP), VictoriaLogs, Zabbix, Robusta.
- **Kubernetes:**
  - kubernetes/core, kubernetes/logs, Kubernetes MCP (OAuth/Dex per-user), Kubernetes Remediation MCP.
  - Docker, Helm, OpenShift, KubeVela, ArgoCD, Cilium, Crossplane, Inspektor Gadget.
- **Messaging, CI and other:** Kafka, RabbitMQ, Jenkins (MCP), Prefect (MCP); bash, connectivity_check, internet/fetch, HTTP/API toolsets.
- **Databases:** ClickHouse, MariaDB, MySQL, PostgreSQL, SQLite, SQL Server/Azure SQL, MongoDB, MongoDB Atlas.
- **Knowledge and ITSM:** ServiceNow tables, Confluence (native and MCP), Atlassian Rovo MCP, Notion, Slab, GitHub MCP, GitLab MCP.
- **Not toolsets:**
  - PagerDuty, OpsGenie, Jira and GitHub are CLI **investigation sources** (`holmes investigate …`). They write findings back only with `--update` (`holmes/main.py`).
  - The Operator posts to Slack, PagerDuty and webhook destinations.
  - There is no Slack-reading toolset in OSS; Slack history recovery appears in the Robusta context only.
- **MCP client:** remote (SSE/streamable HTTP), OAuth, `allowed_tools`, periodic tool refresh.
- **Read-only vs write-capable:**
  - Built-ins are read-only by design.
  - Write-capable: the remediation MCP (gated), GitHub/GitLab MCPs (can open PRs; depends on token scope), ServiceNow/ticket `--update`, bash (if allowlists permit), and arbitrary MCPs.
  - **Upstream has no per-tool "mutating" flag**, so the safety guarantee rests on credentials plus `approval_required_tools`.

### 4. Architecture

- **Server endpoints (0.50 `server.py`):** `POST /api/chat`, `GET /api/model`, `GET /api/info`, `POST /api/oauth/callback`, `POST /api/admin/reload[/toolsets|/models]`, `/healthz`, `/readyz`.
  - `/api/investigate`, `/api/workload_health_check` and `/api/issue_chat` **no longer exist**.
- **Auth:** a single shared API key (`X-API-Key` or Bearer). There is no per-user auth on the server.
- **`/api/chat` request fields:** `ask`, `conversation_history` (client-held and stateless; the first message must be the system prompt), `model` (a `modelList` key), `response_format` (JSON-schema structured output), `images`, `stream`, `frontend_tools`, `frontend_tool_results`, `additional_system_prompt`, `behavior_controls`, `conversation_id`, `request_source`.
  - "Fast mode" is the default: TodoWrite planning is off.
- **SSE events:** `start_tool_calling`, `tool_calling_result`, `ai_message`, `ai_answer_end`, `approval_required`, `token_count`, `conversation_history_compaction_start` and `conversation_history_compacted`, `error`.
- **LLM loop** (`holmes/core/tool_calling_llm.py`):
  - `max_steps` defaults to 100 (`config.py:113`); tools are withheld on the final step.
  - Up to 16 tool calls run in parallel, with a repeated-tool-call check.
  - Oversized tool results spill to disk with a preview, and the LLM reads them back with `cat` (`TOOL_MAX_ALLOCATED_CONTEXT_WINDOW_PCT`).
  - History compaction summarises with the LLM, in chunks when needed (`docs/reference/context-management.md`).
  - LLM 429/503 errors are retried with backoff.
- **Models:** any provider via LiteLLM (≥1.84 pinned for a CVE), plus Robusta-hosted models. Per-model limits are reported in `/api/info`.
- **Cost:** token, cost and cached-token data arrive in SSE metadata.
- **Tracing:** OpenTelemetry traces and metrics (Dynatrace, Grafana Cloud, Langfuse) and Braintrust for evals (`docs/reference/opentelemetry.md`).
- **Evals:**
  - About 294 cases under `tests/llm/fixtures/test_ask_holmes`, plus compaction and checks fixtures.
  - LLM-as-judge (currently gpt-6.1-sol-medium).
  - Weekly "fast benchmark": 22 regression cases, published at `docs/development/evaluations/history/`.
- **Latest published results (2026-11-04, fast benchmark):**

  | Model | Pass rate |
  |---|---|
  | gpt-6.1-sol-high | 100% |
  | kimi-k3 | 100% |
  | opus-5.5-medium | 95% |
  | deepseek-v4-pro | 86% |
  | sonnet-5.5-medium | 86% |
  | gemini-3.1-pro | 77% |
  | glm-5.3 | 73% |
  | haiku-4.5 | 68% |

  These are small samples (n=22, one iteration), so treat them as indicative only.

### 5. Enterprise weaknesses

- **Hallucination guards are prompt-level only:** "constrain impact claims to observed evidence" and multi-cluster scope-awareness. There is no deterministic claim verification, which our eval grading must provide.
- **Auth and RBAC:** one static API key per server. User identity (`user_id`) only matters for Robusta personal skills.
  - Per-user data access exists only for the K8s MCP (OAuth, Dex, OpenShift).
  - There is no RBAC on which tools or approvals a given user may trigger.
- **Multi-tenancy:** one Holmes per cluster or account. Tenancy comes from Robusta's Supabase account model (SaaS). Only Prometheus has a tenant header.
- **Audit:** OpenTelemetry traces are upstream's "audit trail". There is no tamper-evident action ledger or approval record in OSS. Approval JWTs prove the tool call was proposed by Holmes, not who approved it.
- **Redaction / PII:**
  - The k8s toolset excludes secrets and request-context headers are redacted.
  - There is **no general PII or secret redaction** before data goes to the LLM.
- **Rate limiting:** the server only retries outbound LLM calls. It has no inbound rate limiting and no action rate limiting or loop breaker.
- **Scaling and state:**
  - The OSS server is stateless; the client carries history.
  - The async conversation worker, conversation storage, global instructions and usage events require Robusta's Supabase DAL (SaaS).
  - The auto executor runs one conversation at a time by default (0.44).
- **Memory and learning:**
  - There is no OSS memory store.
  - "Skill suggestion" (`SuggestSkills`) is a **frontend tool supplied by the Robusta UI**. The model proposes reusable skills from an investigation, and evals 271–282 test the closed loop. It is not an OSS learning store.
- **Topology:** none. kube-lineage was *removed* in 0.43, and there is no service graph or CMDB. Freshworks says it plans to use Freshservice CMDB and change history; that will be commercial.
- **Change correlation:** only ad hoc, through ArgoCD, GitHub or k8s events. There is no change timeline. The operator's "deployment verification" is the closest thing.
- **Other:**
  - The operator is alpha.
  - Bash prefix allowlists are acknowledged as weak.
  - There have been frequent security fixes (CVE-2026-48710, injection and SSRF fixes in 0.40), which argues for close pinning and review.

### 6. Licensing, governance and commercial

- **License:** Apache-2.0 (`LICENSE`).
- **CNCF:** Sandbox, accepted 2025-10-08. I found no evidence of an incubation application.
- **Maintainers:** `MAINTAINERS.md` lists 13. 12 are Robusta and 1 (Qingchuan Hao) is Microsoft, so this is effectively a single-vendor project.
- **Robusta was acquired by Freshworks**, announced 2026-10-28 ("little changes today"). Plans: integrate into Freshservice and FireHydrant, using CMDB and change data. Sources: https://home.robusta.dev/blog/robusta-joins-freshworks and https://www.cncf.io/projects/holmesgpt/
- **SaaS-only ("Robusta Enterprise"):**
  - Conversation storage and the worker, the web UI and Slack bot with approval UX, global instructions and personal skills, SuggestSkills.
  - Usage events, Robusta-hosted models, cross-cluster relay and remote tool execution, Robusta Platform MCP.
- **OSS:** the agent, all toolsets, MCP client, skills, operator, Helm chart, remediation MCP, evals.
- **Inference (uncertain):** future CMDB and change-correlation features are likely to land in Freshworks products rather than OSS.

---

### Implications for building remediation on top of HolmesGPT

**Rely on upstream for:**
- The investigation loop: tool orchestration, context spill and compaction, LiteLLM model breadth, MCP client.
- The toolset and skills ecosystem (`custom_toolsets`, `custom_skill_paths`, `skill_repos`).
- OpenTelemetry/Langfuse traces and token/cost metadata.
- The eval harness approach.
- `frontend_tools` pause mode as the *proposal channel*. It fits our invariant well: Holmes never executes, the client receives the arguments, and we resume with a result such as "proposal recorded, awaiting approval".

**Do not rely on upstream for:**
- **Execution or approval.** Upstream approval is enforced inside the Holmes process, proves only that Holmes proposed the call (not who approved), stores no approver identity, and the remediation MCP is bypassable with its token. Keep our signed-card, approver-by-account-ID, deny-wins model and the external actuator.
- **Do not install the Kubernetes Remediation MCP into Holmes.** That would put a write credential in the investigator's reach. If useful, borrow its policy ideas (fixed auto/human split per tool, argv allowlists, diagnostic target policy) for our actuator's catalog.

**We must build ourselves:**
- An action catalog with typed, parameter-validated actions, levels, blast radius, preconditions, postconditions and rollback.
- The approval broker: chat cards, quorum or roles, expiry. Plus an audit ledger, rate limits, a loop breaker and Alertmanager confirmation.
- Per-user RBAC and multi-tenancy, inbound auth beyond a shared key, and PII/secret redaction before the LLM sees data.
- Incident memory and learning: our own equivalent of the SaaS-only SuggestSkills loop, with human review of generated skills.
- Topology/service graph and change correlation (deploys, config, feature flags). Upstream removed lineage and offers none.
- Claim-grounding checks. The prompt guard is soft.

**Drift risks and mitigations:**
1. **The `/api/chat` contract churns often.** `/api/investigate` was removed in 0.22 and `follow_up_actions` in 0.46. Approval fields have been env-gated since 0.50. *Mitigation:* contract tests in CI for `approval_required`, `pending_frontend_tool_calls`, `frontend_tool_results`, the `stream=true` requirement, tool-name collisions and the history shape.
2. **Our design and upstream's are converging on the same SSE event.** A future change that gates or reshapes `approval_required` for frontend tools too would break proposals. Re-run evals and contract tests on every digest bump, as we already do.
3. **Helm-chart defaults could break connectivity if we ever adopt the chart.** The API key (0.49), NetworkPolicy (0.50) and `mcpAddons.auth` rename (0.50) would all need handling. Our podman install already sets `HOLMES_API_KEY`.
4. **Vendor concentration.** Maintainers are almost all Robusta, now Freshworks, and enterprise features are moving to SaaS. Keep the Holmes coupling thin (one bridge module, the `/api/chat` contract only) so the investigator could be swapped.
5. **Security cadence.** Frequent CVE and injection fixes mean we should keep the digest pin and renovate to track new releases. Disabling bash, kubectl-run (already removed upstream), internet and the remediation MCP stays correct.

Sources: https://github.com/HolmesGPT/holmesgpt/releases, https://hub.docker.com/v2/repositories/robustadev/holmes/tags, https://holmesgpt.dev/latest/data-sources/builtin-toolsets/kubernetes-remediation-mcp/, https://github.com/HolmesGPT/holmesgpt/issues/490, https://github.com/HolmesGPT/holmesgpt/issues/616, https://github.com/HolmesGPT/holmesgpt/pull/2696, https://github.com/HolmesGPT/holmesgpt/pull/1688, https://www.cncf.io/projects/holmesgpt/, https://home.robusta.dev/blog/robusta-joins-freshworks. Repo files are cited inline (`server.py`, `holmes/core/tools.py`, `holmes/config.py`, `docs/reference/http-api.md`, `docs/reference/context-management.md`, `docs/data-sources/*`, `helm/holmes/values.yaml`, `MAINTAINERS.md`).
