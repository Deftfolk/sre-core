> Research note, 2026-12-24. Produced by a research agent for the off-the-shelf rearchitecture (`docs/REMEDIATION-ROADMAP.md`); key claims spot-checked there. Vendor figures are vendor claims unless marked otherwise.

## Report: existing open-source tools for the non-execution gaps around HolmesGPT

Checked against primary sources on 2026-12-24. Repo and release facts come from the GitHub API or `gh`. Anything I inferred is marked **(inference)**.

**Repo note:** `docs/REMEDIATION-ROADMAP.md` is not on `main`. It exists only on branch `docs/remediation-roadmap` (commit 8662595), along with `docs/research/01-05`. I read it from there.

### Short answer
The pieces are mostly off the shelf. HolmesGPT 0.50.0 (Apache-2.0, released 2026-12-19) does not do three things out of the box:
- **Receive Alertmanager webhooks.** It can only pull alerts.
- **Run an open-source interactive chat bot.** Its Slack, Teams and Backstage front ends are all Robusta products.
- **Redact anything before the model.**

Each gap has an existing tool, but two still need a small amount of glue:
- **Intake:** something that receives the webhook and calls HolmesGPT's `/api/chat`.
- **Chat:** a way to approve in chat with identity checks. No open-source tool meets sre-core's approval invariants.

### Table

| Gap | Recommended tool | How it connects to HolmesGPT | Maturity and license | Custom code left |
|---|---|---|---|---|
| 1. Redaction before the model | LiteLLM proxy + Presidio guardrail | Set `OPENAI_API_BASE` to the proxy and use `model: openai/<alias>`. The proxy masks every message before forwarding it. | LiteLLM is MIT outside `enterprise/`. Presidio is MIT. Secret detection is enterprise-only. LiteLLM had two supply-chain compromises in 2026. | Custom regex recognizers for secrets (config, not code). Keep the observer's own redaction as a second layer. |
| 2. Intake, grouping, dedup | Alertmanager `group_by`, inhibition and `webhook_config` | No native path. HolmesGPT only pulls (`holmes investigate alertmanager`). Operator alert triggers are "planned". | Alertmanager v0.35.1, Apache-2.0 | A small webhook → `/api/chat` receiver. Could reuse `holmes-alert-bridge` (Apache-2.0, Go) or Keep workflows. |
| 2b. Alert hub (optional) | Keep | Generic `http_provider` step calling `/api/chat`. Keep has **no** HolmesGPT provider. | MIT core, `ee/` commercial. Elastic-owned. v0.55.0 (2026-11-03). Activity has slowed. | Workflow YAML |
| 3. Chat notifications | Alertmanager `mattermost_config`/`slack_config`/`msteams_config`, plus HolmesGPT Operator destinations (Slack, PagerDuty, webhook) | Operator `mode: alert` destinations. These are one-way. | Operator CRDs are `v1alpha1`, marked Alpha | None for notifications |
| 3b. Interactive Q&A and approval | Nothing open source fits. Robusta's bot is SaaS. Mattermost Agents is a separate agent. | n/a | OSS Slack bot is issue #2722: open, "Todo", no maintainer reply | Chat adapter plus identity-bound approval (keep sre-core's) |
| 4. Policy at the target (Kubernetes) | Kyverno `ValidatingPolicy` (CEL) or native `ValidatingAdmissionPolicy`; Gatekeeper as the alternative | Outside HolmesGPT. It bounds the executor's ServiceAccount. | Kyverno is CNCF Graduated, v1.20.0, Apache-2.0. Gatekeeper v3.24.0. | Policies only |
| 4b. Policy at the target (hosts) | AAP/AWX policy-as-code (OPA) on job templates and inventories, plus sudoers/SELinux | Outside HolmesGPT | AAP 2.5.5+ feature-flagged. The AWX code has the flag, but AWX's last release was 24.6.1 (2024). | Rego policies |
| 5. Secrets | OpenBao + External Secrets Operator | Secrets become environment variables via `extraEnvVarsSecrets` and `additionalEnvVars` | OpenBao is MPL-2.0, an OpenSSF Sandbox project, v2.7.4. ESO is Apache-2.0. | None |
| 6. Memory, change and topology context | `skill_repos` (reviewed learnings in git), ArgoCD, GitHub MCP and Kubernetes toolsets; Backstage MCP Actions | Built-in toolsets; remote MCP | Backstage MCP Actions is upstream Backstage. HolmesGPT's Backstage integration is Robusta closed beta. | Postmortem → skill pull-request drafting (small) |
| 7. Evals | promptfoo (or Inspect or DeepEval) driving `/api/chat` | HTTP provider against the server | promptfoo MIT (OpenAI-owned), Inspect MIT, DeepEval Apache-2.0 | Port cases to YAML; keep the checksum gate |
| 8. Observability and budgets | HolmesGPT OTel → Langfuse; LiteLLM per-key and per-team budgets | `OTEL_EXPORTER_OTLP_ENDPOINT`, `HOLMES_LANGFUSE_ATTRIBUTES=true`; virtual key per product | Langfuse MIT core (ClickHouse-owned); LiteLLM budget code is MIT | None |
| 9. Deploy | HolmesGPT Helm chart on kind or k3s | Native | Chart in repo `helm/holmes`; operator is `operator.enabled` | Values files, not roles |

### Findings by gap

**1. Redaction.** HolmesGPT documents LiteLLM Proxy as a supported OpenAI-compatible endpoint, configured with `OPENAI_API_BASE` and an `openai/` model prefix ([docs](https://holmesgpt.dev/0.50.0/ai-providers/openai-compatible/)).

Tool results are covered, not only the user prompt. I read LiteLLM's `presidio.py`: `_mask_message_texts` loops over every message's `content`, whatever its role, so `role=tool` results get scanned ([source](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/guardrails/guardrail_hooks/presidio.py)). The docs say the same thing: "Presidio still scans message text and tool results". Tool-call arguments are masked only when `pii_entities_config` is set ([docs](https://docs.litellm.ai/docs/proxy/guardrails/pii_masking_v2)).

What it costs:
- **Licensing:** the Presidio hook sits outside `litellm/enterprise/`, so it is MIT. The detect-secrets-style secret detectors (`secret_detection.py` and the token recognizers) are under `enterprise/`, which is commercial ([LICENSE](https://github.com/BerriAI/litellm/blob/main/LICENSE)). Presidio's built-in recognizers target PII, so for tokens and keys you add regex recognizers (LiteLLM accepts a custom-recognizer JSON).
- **Latency (no published numbers):** "analyzer latency grows with payload size". **(inference)** HolmesGPT re-sends the whole conversation history on every iteration, so each step re-scans earlier tool results. Expect latency to grow with the number of steps, and expect masked hostnames or IPs to make the investigation worse.
- **Self-hosting:** the Presidio analyzer and anonymizer containers are free (MIT, [repo](https://github.com/microsoft/presidio)).

**Security note.** LiteLLM was compromised twice in 2026: 1.82.7/1.82.8 in March ([LiteLLM post](https://docs.litellm.ai/blog/security-update-march-2026)), and 1.107.0 including Docker images in October ([LiteLLM post](https://docs.litellm.ai/blog/security-incident-oct-21-2026), [Microsoft](https://www.microsoft.com/en-us/security/blog/2026/10/23/inside-the-litellm-1-107-0-supply-chain-compromise-credential-theft-through-python-startup-hooks/)). Pin by digest.

HolmesGPT itself has nothing for redaction. Its "transformers" only summarize output and are legacy ([docs](https://holmesgpt.dev/0.50.0/development/transformers/)). The "tool execution safety" page covers memory caps only ([docs](https://holmesgpt.dev/0.50.0/data-sources/tool-execution-safety/)).

**2. Intake.**
- `holmes investigate alertmanager` is a pull-based CLI with `--alertmanager-label` and `--alertmanager-alertname` filters ([walkthrough](https://holmesgpt.dev/0.50.0/walkthrough/investigating-prometheus-alerts/)).
- The HTTP API exposes `/api/chat`, the reload endpoints and health checks. It has no webhook intake and no MCP server, and the client carries `conversation_history` ([API](https://holmesgpt.dev/0.50.0/reference/http-api/)).
- The Operator's only trigger is `deploymentRollout`. Alert sources are "planned" ([docs](https://holmesgpt.dev/0.50.0/operator/triggered-health-checks/)).
- Robusta's open-source runner (MIT, 0.57.0) doesn't fill the gap. Its Holmes features ("Ask Holmes", triggered workflows) connect to the Robusta platform, and its chat API "is not available in the open-source version" ([holmes-only.rst](https://github.com/robusta-dev/robusta/blob/master/docs/setup-robusta/holmes-only.rst), [holmes-chat-api.rst](https://github.com/robusta-dev/robusta/blob/master/docs/configuration/holmesgpt/holmes-chat-api.rst)).
- The closest existing replacement for sre-core's polling bridge is `holmes-alert-bridge` ([gitlab](https://gitlab.com/yuccastream/holmes-alert-bridge), Apache-2.0). It acknowledges fast, then applies an allowlist, dedup, throttling (2 per hour, 10 per day), SQLite or Postgres state, and Slack/Telegram/email/webhook output. Mattermost is only planned ([Tuna write-up](https://tuna.am/en/blog/holmesgpt-aiops/)). It is a single-company project. I have not verified its code.
- Keep (MIT core, [LICENSE](https://github.com/keephq/keep/blob/main/LICENSE)) has dedup and correlation, workflows and many providers, Mattermost among them. Its repo tree has **no** HolmesGPT provider (I checked). HolmesGPT's own API page does mention "Keep workflows" calling the server. Elastic bought Keep in May 2025 ([BusinessWire](https://www.businesswire.com/news/home/20250521686867/en/Elastic-Completes-Acquisition-of-Keep)). AI correlation is enterprise-only according to a competitor's review, which I have not verified ([Aurora](https://www.aurorasre.ai/blog/keep-vs-aurora-open-source-aiops)).

**3. Chat.**
- The Slack and Teams bots are labelled "3rd party" and come through Robusta ([Teams](https://holmesgpt.dev/0.50.0/installation/teams-installation/), [Slack](https://holmesgpt.dev/0.50.0/installation/slack-installation/)).
- The open-source bot proposal, [#2722](https://github.com/HolmesGPT/holmesgpt/issues/2722), is open with no maintainer reply.
- Operator destinations are one-way only ([docs](https://holmesgpt.dev/0.50.0/operator/destinations/)).
- Alertmanager v0.35.1 has a native `mattermost_config` receiver ([config docs](https://github.com/prometheus/alertmanager/blob/v0.35.1/docs/configuration.md)).
- Mattermost Agents (Apache-2.0) has per-tool approval tied to the conversation's *initiator* and is an agent in its own right. Two catches:
  - Auto-run policies need an Enterprise license, and "Remote MCP tools don't run at all below Enterprise" ([tool_approval.md](https://github.com/mattermost/mattermost-plugin-agents/blob/master/docs/tool_approval.md)).
  - Approval by the initiator doesn't give separation of duties. **(inference)** It cannot satisfy sre-core's invariant 1.
- Botkube has had no push since 2024-12-11. Errbot (GPL-3.0) and Hubot (MIT) are maintained but are generic frameworks (GitHub API).

**4. Policy.**
- Kyverno: CNCF Graduated ([CNCF](https://www.cncf.io/announcements/2026/03/24/cloud-native-computing-foundation-announces-kyvernos-graduation/)). 1.19 moved to CEL `ValidatingPolicy`/`DeletingPolicy` and 1.20 removes `ClusterPolicy` ([blog](https://kyverno.io/blog/2026/08/20/announcing-kyverno-release-1.19/)). CEL policies can match `DELETE` operations and label selectors.
- Native `ValidatingAdmissionPolicy` does the same with no extra component ([k8s docs](https://kubernetes.io/docs/reference/access-authn-authz/validating-admission-policy/)).
- Hosts: AAP's OPA policy enforcement attaches to job templates, inventories or organizations ([AAP 2.6 docs](https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.6/html/configuring_automation_execution/controller-pac), [examples](https://github.com/ansible/example-opa-policy-for-aap)). AWX has `FEATURE_POLICY_AS_CODE_ENABLED` in `awx/settings/defaults.py`, but AWX hasn't tagged a release since 24.6.1.
- Podman and systemd have no admission layer. **(inference)** The controls there are host sudoers, SELinux and a narrow Ansible inventory.

**5. Secrets.**
- OpenBao: "managed by the Linux Foundation's OpenSSF", Sandbox ([openbao.org](https://openbao.org/)), MPL-2.0 (GitHub API).
- ESO reaches OpenBao through its Vault provider ([ESO](https://external-secrets.io/latest/provider/openbao/)).
- Vault itself is BSL since 2023 (not re-fetched).

**6. Memory and context.**
- `skill_repos` git-syncs SKILL.md files every 5 minutes. Reviewed postmortem learnings merged as pull requests become retrievable without code ([docs](https://holmesgpt.dev/0.50.0/reference/skills/)).
- The ArgoCD toolset is read-only, with `argocd_app_history` and `argocd_app_diff` ([docs](https://holmesgpt.dev/0.50.0/data-sources/builtin-toolsets/argocd/)).
- GitHub/GitLab MCP, Confluence and Notion toolsets exist ([sitemap](https://holmesgpt.dev/latest/sitemap.xml)).
- Backstage's `plugin-mcp-actions-backend` exposes catalog actions as MCP tools. Exclude the destructive ones, `register-entity` included ([docs](https://backstage.io/docs/next/ai/mcp-actions/)). HolmesGPT can consume it as a remote MCP server **(inference)**.
- Incident platforms: Grafana OnCall OSS is archived (AGPL-3.0, last push 2026-03-24). Netflix Dispatch is archived. Keep is the open-source option left standing.

**7. Evals.** HolmesGPT's harness has several limits ([adding](https://holmesgpt.dev/0.50.0/development/evaluations/adding-evals/), [running](https://holmesgpt.dev/0.50.0/development/evaluations/running-evals/)):
- It needs a source checkout (pytest plus `tests/llm/fixtures/.../test_case.yaml`).
- The judge must be OpenAI or Azure (`CLASSIFIER_MODEL`).
- It mostly assumes `RUN_LIVE` with kubectl setup.
- Braintrust is optional.
- There is no documented external fixture directory.

So it doesn't fit as a product gate **(inference)**. promptfoo (MIT, joined OpenAI [March 2026](https://openai.com/index/openai-to-acquire-promptfoo/)) can drive `/api/chat` over HTTP with assertions plus LLM rubrics, and runs in CI. Inspect (MIT, v0.3.298) and DeepEval (Apache-2.0) are alternatives.

**8. Observability and budgets.**
- HolmesGPT emits GenAI spans and token metrics, and needs `HOLMES_LANGFUSE_ATTRIBUTES=true` for Langfuse ([docs](https://holmesgpt.dev/0.50.0/reference/opentelemetry/)).
- HolmesGPT has **no** cost or token caps.
- LiteLLM's budget and rate-limit code (`proxy/auth/host/steps/budgets.py`, `dynamic_rate_limiter*`) is in the MIT tree, with no `premium_user` gate in `budgets.py` (I checked). Its audit logging is enterprise.
- Langfuse is MIT outside `ee/` and is now ClickHouse-owned ([LICENSE](https://github.com/langfuse/langfuse/blob/main/LICENSE)).

**9. Deploy.**
- The chart's `values.yaml` has `apiAuth`, `toolsets`, `mcp_servers`, `customSkillPaths`, `skillRepos`, `modelList`, `networkPolicy` and `operator.enabled: false` ([values](https://github.com/HolmesGPT/holmesgpt/blob/0.50.0/helm/holmes/values.yaml)).
- A Docker Compose path exists, but its docs don't mention Podman ([docs](https://holmesgpt.dev/0.50.0/installation/docker-compose-installation/)).
- kind auto-detects Podman, but rootless mode needs extra setup ([kind](https://github.com/kubernetes-sigs/kind/blob/main/site/content/docs/user/quick-start.md)).
- **(inference)** Moving means: kind or k3s on Podman machine, kube-prometheus-stack, the holmes chart, LiteLLM and Presidio charts, and ESO. Ansible shrinks to `kubernetes.core.helm` calls. The observer's host access (Podman socket) doesn't fit inside a cluster, so the observer either stays as a host service exposed as an MCP or HTTP toolset, or is replaced by the docker toolset.

### Temporal alongside HolmesGPT (inference, beyond execution)
Temporal (MIT, v1.32.4) is what you would use to orchestrate intake → investigate → wait for approval → execute:
- Signals carry approvals, with durable timers where a timeout counts as a deny ([cookbook](https://docs.temporal.io/ai-cookbook/human-in-the-loop-python)).
- Child workflows run per investigation and are cancelled when the alert resolves ([Sherlocks case study](https://temporal.io/blog/how-sherlocks-ai-uses-temporal-to-orchestrate-ai-agents-for-incident-resolution)).
- It would replace the bridge's tick loop, state files, retries and "wait for budget" logic.

It is not configuration: workflows are SDK code, and it needs its own server plus a database. It's worth it only if you want R4.4-style durability and HA, not for a single-host install.

### Minimal glue that stays custom
1. **Alertmanager webhook → `/api/chat` receiver.** Acknowledge fast, allowlist, dedup per fingerprint, re-investigation cooldown, post the result to the incident record and chat. About 200–400 lines, or adopt holmes-alert-bridge and add Mattermost.
2. **Chat approval adapter that enforces invariant 1.** Bot-authored, unedited, top-level card; approver checked by account ID; deny wins; then hand off to AWX or Temporal. No open-source tool does this.
3. **Signed proposal and ledger contract** (keep sre-core's) and the mapping from proposal to AWX job template.
4. **Pack-to-config rendering.** The Helm values, Alertmanager routes, LiteLLM keys and budgets, and Kyverno/OPA policies per product (templates, not logic).
5. **Postmortem → skill/eval-case pull-request drafter** (optional, small).
6. **Eval gate wrapper.** promptfoo cases plus sre-core's checksum and pin rule.

The custom WebSocket client, polling loop, budget accounting, redaction in the investigation path, tracing and the custom eval runner can all be retired.
