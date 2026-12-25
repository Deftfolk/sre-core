> Research note, 2026-12-24. Produced by a research agent for `docs/REMEDIATION-ROADMAP.md`; key claims were spot-checked (see the roadmap). Vendor figures are vendor claims unless marked otherwise.

## NeuBird (formerly Hawkeye) competitive teardown, as of 2026-12-24

Almost every metric below is NeuBird's own claim. There is no independent benchmark and no Forrester coverage, and the public review base is very small: about 6 G2 reviews, per an aggregator.

### 1. Positioning and company
- **Category and tagline.** They call themselves "the AI SRE" and run on the customer's existing observability stack. Tagline: "Never solve the same incident twice." They claim the whole lifecycle: resolve, prevent, and run routine operations between incidents. https://neubird.ai/
- **Product evolution:**
  - Hawkeye was the original product, GA in Dec 2024.
  - Falcon (Apr 2026) is the newer engine. It adds prediction, with a claimed 72h forecast window at "~92% confidence."
  - FalconClaw is a skills hub compatible with the OpenClaw ecosystem; 15 skills at tech preview.
  - Agentic Reliability Center (ARC) went GA on Oct 14, 2026. It governs every agent that touches production and includes a governed LLM gateway.
  - Incident Command launched Nov 30, 2026 at re:Invent.
  - Sources: https://venturebeat.com/security/ai-agents-that-automatically-prevent-detect-and-fix-software-issues-are-here, https://neubird.ai/press
- **Target buyer.** Enterprise I&O, SRE and engineering leadership in regulated industries: healthcare, banking, retail. They also pitch to leaders as a governance layer for agents ("leadership brief", per-team cost attribution).
- **Founders.** Goutham (Gou) Rao (CEO) and Vinod Jayaraman (CTO), previously of Portworx (sold to Pure Storage) and Ocarina (sold to Dell). COO is Venkat Ramakrishnan. https://neubird.ai/company
- **Funding.** About $64M in total. The latest round was $19.3M on Apr 6, 2026, led by Xora Innovation (Temasek-backed). Earlier backers are Mayfield, M12 (Microsoft; led an earlier $22.5M extension), StepStone and Prosperity7. https://www.businesswire.com/news/home/20260406552258/en/, https://www.tamradar.com/funding-rounds/neubird-ai-19-3m-agentic-sre
- **Customers on the site.** RH, Greenlight, DeepHealth, DemandTec, Everpure, Reltio, LTK, Agero, AIS, Commonwealth Bank and SAP. The last five are logos only. https://neubird.ai/customers
- **Partnerships:**
  - Microsoft: M12 is an investor; there is an Azure Marketplace listing; Azure SRE Agent connects to the Hawkeye MCP server (Mar 2026). https://techcommunity.microsoft.com/blog/appsonazureblog/get-started-with-neubird-hawkeye-mcp-server-in-azure-sre-agent/4504860
  - AWS: Generative AI Accelerator, an APN blog post on Bedrock, and AWS Marketplace listings. https://aws.amazon.com/blogs/apn/how-neubirds-hawkeye-transforms-it-operations-with-amazon-bedrock/
- **Analyst coverage.**
  - Gartner Cool Vendor (ITOps leveraging GenAI, Oct 2024).
  - Gartner Hype Cycle sample vendor (SRE / AIOps, 2025).
  - They host the 2026 Gartner AI SRE Market Guide. It is not confirmed that NeuBird is a Representative Vendor in it; Komodor and NOFire are.
  - https://neubird.ai/blog/neubird-named-gartner-cool-vendor, https://neubird.ai/resources/market-guide-for-ai-site-reliability-engineering-tooling

### 2. Core capabilities
- **Investigation engine, a documented 7-step loop** (https://docs.neubird.ai/concepts/how-it-works/):
  1. Pull similar past incidents from a ChromaDB vector store as hypotheses.
  2. Build a dynamic plan by incident class (performance, availability, configuration, deployment).
  3. The LLM (Claude or GPT) writes SQL against a "unified data layer," plus Python, to fetch and compute.
  4. That code runs in an ephemeral sandbox isolated per customer.
  5. A single query syntax spans all sources, using short-lived read-only credentials and schema-on-read.
  6. Refine iteratively, with assertions steering the loop.
  7. Produce an RCA with an evidence chain and remediation steps.
  - Key design choice: the LLM sees only metadata (schemas, field names, timestamps), never raw telemetry. This is their privacy and token-efficiency story; they claim "~90% lower token spend."
- **Telemetry-agnostic, query-in-place.** No agents in clusters, no data copied. Sources: metrics, logs, traces, alerts, tickets, changes, config, runbooks, code and CMDB. https://neubird.ai/platform
- **Memory / "context graph."** Shared across agents. Stores topology, investigation history (hypotheses tested and ruled out), failure patterns, actions and outcomes, and human corrections ("facts pinned, inferences overruled"). Conclusions only, no raw data. It is inspectable, correctable and tenant-scoped. https://neubird.ai/platform
- **Topology.** A "Living Architecture Model" and an "Advanced Context Map" track the dependency graph, blast radius and deployment drift. There is no explicit change-correlation feature; changes are ingested as signals, and customer stories cite finding "the change that reached further than intended."
- **Alert triage and noise.** The free Triage agent monitors continuously. A Cluster agent groups about 5 alerts per run. They cite alert tuning and "runbook drift" detection. RH case: about 4,000 alerts cut to about 1,000. https://neubird.ai/pricing
- **Proactive detection.** Drift and capacity warnings "30–60 min before alerts." Falcon's "Sentinel Mode" sweeps clusters. The Analyst agent covers cost, risk and health, and they attribute model and cloud spend by team.
- **Incident Command** (https://neubird.ai/platform/incident-command):
  - Bridge: the agent joins Zoom, Teams or Meet calls and takes voice direction.
  - Flows: encodes the team's incident process — notifications, tickets, status pages, escalation.
  - Canvas: interactive evidence views.
  - Gaps: no dedicated timeline feature. Postmortems "start from" the audit log; there is no explicit postmortem drafting.
- **Interfaces.** Web console, Slack and Teams, a desktop app, a terminal CLI, and an MCP server (42 tools via Azure: investigate, RCA, chain of thought, sources and queries, instructions, analytics). Clients: Claude Code, Cursor, Copilot, Codex, Gemini CLI. Desktop hands a diagnosis to a coding agent to write the fix. https://docs.neubird.ai/mcp/overview/
- **Customizing investigations.** Typed "instructions" (SYSTEM, FILTER, RCA, GROUPING) can be replayed against past sessions before they are applied. This is effectively prompt regression testing.

### 3. Remediation: claims vs. evidence
- **Marketing claims a remediation model they call "Earned Write Access"** (v1.0, July 2026; https://neubird.ai/earned-write-access):
  - Levels: L0 read and recommend; L1 human-gated (one click, showing the exact CLI command, scope and blast radius); L2 policy-bounded auto-execution; L3 "earned autonomy."
  - Writes are scoped per service and runbook, never global.
  - Promotion requires >94% RCA accuracy plus deterministic rollback. The agent "can never self-escalate."
  - "Instant auto-rollback if post-remediation metrics drift."
  - An immutable audit trail records who asked, what was read, which model, what changed and who approved.
  - Incident Command uses a parallel Suggest / Recommend / Act dial, set per action, with approval from Slack or the call.
- **Autonomous patching** (Nov 24, 2026; https://neubird.ai/blog/autonomous-patching):
  - Six steps: detect CVE or EOL or drift → scope blast radius → schedule against change windows and freezes → stage plus canary → wave rollout with baseline checks → close the ITSM ticket and store memory.
  - "Act" classes are cert rotations and config-drift fixes on stateless services.
  - OS and dependency patches default to "Recommend."
- **The evidence is inconsistent:**
  - The docs say connections are read-only, "architecturally enforced… technically impossible for NeuBird to modify your systems." https://docs.neubird.ai/concepts/security/
  - Microsoft's Hawkeye MCP guide says it only supplies "ready-to-execute scripts" (for example a kubectl rollback) for humans to copy and paste. None of the 42 tools perform a fix.
  - The product page says it "stages the fix with GitHub-integrated suggestions." No PR-creation API is documented.
  - The Earned Write Access page contradicts itself: every change is "approved by a human at the boundary," yet L2/L3 auto-execute. L2 and L3 are not differentiated, and the proof metrics render as "0%."
  - No published action catalog, signing, rate limits, loop breaker or approver-identity model.
  - **Verdict:** execution is real only in recently announced, marketing-level form (late 2026). In the documented product, NeuBird recommends; it does not execute. Remediation is unverified.

### 4. Integrations (docs sidebar)
https://docs.neubird.ai/platform/guide/connections/
- **Cloud:** AWS, Azure, GCP, Snowflake.
- **K8s:** Kubernetes and OpenShift (on-prem or VPC).
- **Monitoring and APM:** Datadog, Dynatrace, New Relic, Grafana, Prometheus, Tempo, VictoriaMetrics, Elasticsearch, OpenSearch, SignalFx, Sentry, LogicMonitor, Kloudfuse, Last9, Cribl, Azure Data Explorer, Pure1, Split.io.
- **Logging:** Splunk Cloud, Sumo Logic, IBM Cloud Logs. CloudWatch is reached via the AWS connection.
- **Incident and ITSM:** PagerDuty, ServiceNow, Atlassian (Jira/Confluence), incident.io, Rootly, FireHydrant, webhooks.
- **Code and CI:** GitHub, GitLab, Azure DevOps.
- **Chat and meetings:** Slack, Teams, Zoom, Google Workspace.
- **Data:** MongoDB, InfluxDB.
- **Access:** Teleport, NeuBird Proxy (outbound tunnel), generic MCP connection.
- **Missing:** Opsgenie is not listed.
- Integration counts vary across their own pages ("20+", "50+", "100s").

### 5. Enterprise features
- **Deployment:** SaaS; BYO-LLM (your own Bedrock and DocumentDB); private VPC via CloudFormation. On-prem, hybrid and air-gapped were added Jun 17, 2026, "in under an hour." https://www.hpcwire.com/bigdatawire/this-just-in/neubird-ai-expands-production-ops-agent-across-cloud-on-prem-and-air-gapped-environments/
- **Data:** zero telemetry retention, processed in memory only. In VPC mode, only coordination metadata leaves.
- **Compliance:** SOC 2 Type II. ISO 27001, HIPAA and GDPR are not mentioned. The trust center has generic controls (pen testing, encryption) and does not list subprocessors. https://trust.neubird.ai
- **No-training:** the docs say customer data is never used for training.
- **Models:** Claude, GPT, Gemini via Bedrock, Azure OpenAI or Vertex, plus self-hosted models. ARC adds per-agent budgets, caps enforced before each call, and central key rotation.
- **Identity:** SSO, SAML, SCIM and RBAC are not documented anywhere. The only role found is a "read-only account."
- **Tenancy:** multi-team means "projects," per-team policy and cost attribution. Cloud access uses scoped IAM roles with external IDs and STS.
- **Audit:** per-step reasoning audit, plus ARC's immutable action audit.

### 6. Claimed metrics (all self-reported, no published methodology)
- **Headline:** root cause in under 5 min at 94% accuracy (another release says "2-min RCA… under 3 min resolution"); 80% fewer P1 war rooms; 30–60 min early warning; 40% of engineering capacity reclaimed; MTTR down "up to 88–90%."
- **2025 volumes:** 230k alerts resolved, 12k hours and $1.8M saved. Later "1M+ alerts."
- **Falcon:** "3x faster than Hawkeye."
- **Evaluation:** there is an internal "RCA score" tool and replay of instructions against past sessions, but no public eval set. Even their own Resolve comparison page recommends testing on your past incidents. https://neubird.ai/neubird-ai-vs-resolve-ai

### 7. Pricing
- **Unit:** credits per agent run.
  - Triage: free.
  - Investigation: 1 credit.
  - Analyst: 1 credit.
  - Cluster: 2 credits.
  - Discovery: 1 credit per 10 runs.
- **Other terms:** no ingest fees, unlimited alerts. Sizing guide: about 1 credit per 10 alerts. Trial is 14 days, 50 credits, 5 users, 1 project. Pro and Enterprise have custom pricing. https://neubird.ai/pricing
- **Third-party price estimates:** about $25 per investigation (Bronto, Corelayer; unverified). Compare Cleric at about $5 and Datadog Bits at about $2.50–4.
- **Marketplace:** AWS offers pay-as-you-go with 20 free investigations, then a per-investigation fee or 10k-investigation commit. https://aws.amazon.com/marketplace/pp/prodview-gjxqnuba3boy2, https://bronto.io/blog/ai-sre-landscape-2026-66-tools-evaluated

### 8. Weaknesses and gaps
- **Remediation is claimed, not documented.** The docs and the MCP tools are read-only. The autonomy page contradicts itself and has no action catalog, approval identity binding, signing, rate limits or loop breaker.
- **Metrics are unverified.** Inconsistent numbers (2 min vs 5 min; "92% confidence" quoted as accuracy), garbled counters on the customer page, and few named outcome stories.
- **Identity and governance basics are undocumented.** No SSO, SCIM or RBAC docs, no subprocessors list, no ISO or HIPAA.
- **Closed and proprietary.** No self-built tools or skills except via FalconClaw and MCP. Lock-in to their unified data layer.
- **Price.** About $25 per investigation is several times rivals, and an investigation-per-alert model scales with alert noise.
- **Product churn.** Hawkeye → Falcon → ARC → Incident Command in about 12 months, with naming drift (L0–L3 vs Suggest/Recommend/Act).
- **Thin independent validation.** About 6 G2 reviews and no hands-on third-party review.
- **No dedicated incident timeline or postmortem authoring** is described.

### Brief rival comparison
- **Resolve AI** ($1.5B valuation; DoorDash, Coinbase, Zscaler):
  - Has a "Hivemind" graph and verifier agent teams.
  - Is read-only by default, with gated writes: alert silencing, code-fix PRs, GitHub Actions.
  - Is SaaS plus a "Satellite" component, with no on-prem or air-gapped option.
  - Has no public price or accuracy figures.
- **Traversal** ($173M; Amex, DigitalOcean): causal-ML RCA, depends on accurate topology, no public pricing.
- **Cleric** (about $5 per issue, read-only) and **Datadog Bits** (cheap, Datadog-only data) cover the low-cost and single-vendor ends.
- Sources: https://neubird.ai/platform/compare, https://bronto.io/blog/ai-sre-landscape-2026-66-tools-evaluated

### Feature checklist an open competitor must match or beat
- Telemetry-agnostic, query-in-place across 40+ sources (Prometheus, Loki, Tempo, Datadog, Splunk, Elastic, CloudWatch, New Relic, Dynatrace) [table-stakes]
- K8s, OpenShift, AWS, Azure and GCP read connectors with short-lived scoped credentials (STS, workload identity) [table-stakes]
- Auto-investigate every alert from Alertmanager, PagerDuty or webhooks, with free or cheap triage [table-stakes]
- Alert clustering, dedup and noise-tuning recommendations [table-stakes]
- RCA report with evidence chain, the queries and sources used, and a confidence score [table-stakes]
- Change correlation: deploys, config, Git commits, feature flags [table-stakes]
- Service topology / dependency map with blast radius [table-stakes]
- Incident timeline and draft postmortem generation (NeuBird lacks an explicit version) [differentiator]
- Persistent investigation memory, including human corrections, that is inspectable and editable [table-stakes]
- Slack and Teams bot with follow-up Q&A; ITSM updates to ServiceNow, Jira and PagerDuty [table-stakes]
- MCP server and CLI so coding agents (Claude Code, Cursor) can consume diagnoses [table-stakes]
- Metadata-only prompting, or minimized telemetry sent to the LLM, with code-generated queries run in a sandbox [differentiator]
- BYO model (Bedrock, Azure OpenAI, Vertex, local) with per-team token budgets and caps [table-stakes]
- Self-hosted / VPC / air-gapped deployment [table-stakes vs NeuBird; open source makes it a differentiator]
- SSO (OIDC/SAML), SCIM, RBAC per team and project [table-stakes; NeuBird publishes no docs on these]
- Immutable audit trail of reads, model calls, approvals and actions [table-stakes]
- SOC 2 support artifacts, subprocessor transparency, no-training guarantee [table-stakes]
- Graduated autonomy, set per action class and per service, that the agent can never self-escalate [table-stakes]
- Published, signed action catalog with exact-command approval cards bound to approver identity; deny wins [differentiator]
- Rate limits, loop breaker, alert-resolution confirmation, postconditions and auto-rollback on metric drift [differentiator: NeuBird claims some of this but documents none]
- Remediation actions: rollback, scale, restart, cordon, silence alert, open PR or Terraform plan, run runbook [table-stakes for 2027]
- Change-window and freeze awareness; canary or wave rollout for actions [differentiator]
- Proactive drift and capacity detection, plus predictive warning [differentiator]
- Cost / idle-resource attribution [differentiator]
- Incident commander mode: join war room and voice calls, run comms and status-page updates [differentiator; NeuBird's newest capability]
- Encoded runbooks/skills library that teams can author and version [table-stakes]
- Public, reproducible eval harness (replay of past incidents, accuracy scoring, regression gate on prompt or skill changes) [differentiator: NeuBird publishes no methodology]
- Transparent pricing, or free open source; no per-alert or per-investigation tax [differentiator]
- Analytics on MTTR, time saved, RCA quality and noise reduction [table-stakes]
