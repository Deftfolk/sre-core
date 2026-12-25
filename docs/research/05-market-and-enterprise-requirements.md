> Research note, 2026-12-24. Produced by a research agent for `docs/REMEDIATION-ROADMAP.md`; key claims were spot-checked (see the roadmap). Vendor figures are vendor claims unless marked otherwise.

# AI SRE market and enterprise remediation requirements (as of 2026-12-24)

**How to read this.** Most of the numbers below come from the vendors themselves, and nobody has checked them independently. I mark them "(vendor claim)". Anything I could not confirm is marked "(?)". Some details come from search-result summaries of third-party blogs, not the primary page. Where the primary page matters, check it before relying on it.

**One point the HolmesGPT researcher should also see.** Freshworks acquired Robusta Dev, the company behind HolmesGPT, around 28 Oct 2026. It had already bought FireHydrant in January 2026. The plan is to put Robusta into Freshservice (using its CMDB and change history) and FireHydrant. Freshworks' announcement does not mention HolmesGPT. HolmesGPT is still a CNCF Sandbox project, and its license is reported as MIT by one source and Apache-2.0 by another. 11 of its 12 listed maintainers are Robusta employees. That makes upstream direction a real dependency risk for us. Sources: [Freshworks](https://www.freshworks.com/theworks/company-news/freshworks-robusta-acquisition/), [beri.net analysis](https://www.beri.net/article/freshworks-robusta-acquisition-holmesgpt-ai-sre-freshservice-firehydrant-customer-continuity).

---

## Part A: Competitors

**Resolve.ai**
- **Investigates:** multi-agent investigation across code, infrastructure and telemetry. It is investigation-first.
- **New in Nov 2026:**
  - "Primary On-call" is GA. The agent takes the page before any human.
  - SRE-1 is its own RCA model: 27B parameters, built on open weights (Qwen) and trained with reinforcement learning. Resolve reports its own benchmark at 6.9% before training and 38.8% after. Running five investigations and merging them reaches 71.4%, at 7.3x the cost. (vendor claim) Sources: [SiliconANGLE](https://siliconangle.com/2026/11/19/resolve-ais-sre-1-model-finds-root-causes-of-production-alerts-as-ai-agents-go-on-call/), [Resolve blog](https://resolve.ai/blog/introducing-sre-1).
- **Remediates:**
  - Depending on what it finds, it can close the alert, mitigate where the team's policy allows, or escalate to a human.
  - Example fixes are rollback, pool tuning, scaling, or a fix PR.
  - After acting, it checks recovery against the production baseline (a closed loop).
  - It describes autonomy as configurable on a graduated trust model. ([product](https://resolve.ai/product/ai-sre))
- **Deployment:** SaaS plus a "satellite" gateway that runs in the customer environment. One older (staging) page says "no write access" and "no data persistence" (?).
- **Compliance:** SOC 2 Type II, HIPAA, GDPR. ([docs](https://docs.resolve.ai/security-and-administration), [trust center](https://trust.resolve.ai/))
- **Company:** more than $190M raised; reported $1.5B valuation. Customers include Coinbase (72% less investigation time, vendor claim), DoorDash, Zscaler, SAP.

**Cleric**
- **What it is:** a "self-learning" AI SRE launched Dec 2025. It keeps memory of past investigations and learns from feedback. ([launch](https://cleric.ai/blog/cleric-launches-the-first-self-learning-ai-sre))
- **Scope has grown:** it now also checks changes in production after deploys, and closes false-positive alerts on its own. ([product](https://cleric.ai/product))
- **Remediates:** it starts read-only. Fixes arrive as pull requests with supporting evidence. Write access is opt-in. It also runs an MCP server for Claude Code and Cursor.
- **Claims (vendor, judged by its own resolution monitor):**
  - It closed 58% of alerts autonomously.
  - 51% of Q3 incidents were fixed with its suggested remediation.
- **Pricing:** published per investigation, at about $5 each ($0.50 per credit, 10 credits). Funding is a $9.8M seed. Named a Gartner Cool Vendor 2025.
- **Self-hosting:** not found (?).

**Traversal**
- **Approach:** a "Production World Model" plus a "Causal Search Engine". It claims to test about 10,000 hypotheses in parallel and discard any that don't fit topology and timing. A "Causal Indexer" compresses telemetry up to 1000x to cut tokens. ([site](https://www.traversal.com/), [causal search](https://www.traversal.com/blog/introducing-causal-search-engine-from-correlated-alerts-to-causally-consistent-diagnoses))
- **Remediates:** it gives a diagnosis plus a "remediation path", which is a recommendation. I found no evidence that it executes.
- **Deployment (strongest in this group):**
  - SaaS, single-tenant, PrivateLink, BYOC (AWS only, in a customer-owned account managed through cross-account IAM), and air-gapped on-prem for early customers.
  - BYOM, including Bedrock in the customer's own account. ([BYOC docs](https://docs.traversal.com/architecture/byoc))
  - Caveat: its web app and authentication are hosted outside the BYOC boundary.
- **Compliance:** SOC 2 Type II. ([security](https://www.traversal.com/security))
- **Benchmarks:** it co-authored ORCA-bench (Columbia and Cornell Tech). There, the best frontier model found every root cause in only 25.3% of medium-difficulty incidents. That is a useful counterweight to vendor accuracy claims. ([accuracy blog](https://www.traversal.com/blog/ai-sre-root-cause-analysis-accuracy))
- **Claims (vendor):** 82% RCA accuracy and 32% MTTR reduction at a Fortune-100 financial company. Customers include AmEx, PepsiCo and DigitalOcean.

**Datadog Bits AI SRE (renamed "Bits Investigation" in 2026)**
- **Status:** GA on 2 Dec 2025. It is aware of telemetry, architecture (service map) and org context. Supports RBAC and HIPAA workloads. ([press release](https://www.datadoghq.com/about/latest-news/press-releases/datadog-launches-bits-ai-sre-agent-to-resolve-incidents-faster/))
- **Mar 2026 update:** about 2x faster. It can start remediation through the Datadog Action Catalog and Workflow Automation (pages, tickets, rollbacks). It proposes code fixes through the Bits Dev Agent. ([blog](https://www.datadoghq.com/blog/bits-ai-sre-deeper-reasoning/))
- **Third-party data sources** (GitHub, ServiceNow, Grafana, Splunk, Sentry) were in Preview as of March 2026.
- **"Bits Autonomous Operations"** is reported to run approved remediations and verify the result (?). This comes from a Rootly summary.
- **Limits:** SaaS only, no BYO LLM, and it works best when the data is in Datadog.

**PagerDuty: "Paige" SRE Agent, Runbook/Process Automation (ex-Rundeck), AIOps**
- **Status:** Paige and the "PD Reliability Platform" went GA on 3 Nov 2026. Topology and Deep Investigation are still in PD Labs. ([product](https://www.pagerduty.com/platform/ai-agents/sre/), [docs](https://support.pagerduty.com/main/docs/sre-agent))
- **Remediation:**
  - It recommends a fix or runs approved automation, such as runbooks, service restarts or Kubernetes actions.
  - Every action needs approval unless an admin grants autonomy.
  - Admins scope integrations and actions per team.
  - The PD Automation Runner reaches behind the firewall without opening inbound connections.
  - It reports whether the fix worked.
  - "Resolve autonomously" is still listed as coming soon.
- **Memory:** it keeps memory across incidents ([blog](https://www.pagerduty.com/blog/ai/we-built-an-sre-agent-with-memory-and-its-transforming-incident-response/)). It reads runbook URLs from alert payloads, but only the first 2,000 characters of custom details.
- **Its own guidance** ([SRE Agent Playbook](https://www.pagerduty.com/eng/the-sre-agent-playbook/)) is close to our design:
  - Classify actions as autonomous, needs-permission or forbidden.
  - Give the agent its own identity.
  - Track approval rate.
  - Avoid approval prompts that people click through without reading.

**incident.io AI SRE**
- **Investigates:** "Investigations" run on a system called Nexus, using alerts, telemetry, code changes and past incidents. It claims to handle "the first 80%" of incident response (vendor claim). It runs only on declared incidents. ([product](https://incident.io/ai-sre))
- **Remediates:** "Code it up" opens a fix PR from Slack. A human reviews and merges it. It never merges or deploys. Its strengths are drafting postmortems, status updates and incident fields.
- **Skills:** announced 15 Dec 2026. They are instructions kept in the customer's repo and reviewed like code ([agentpedia](https://agentpedia.codes/blog/best-ai-sre-incident-agents)). This is similar to our skills plus eval-gate idea.
- **Deployment and price:** SaaS add-on on Pro and Enterprise; price not listed.

**Rootly AI SRE**
- **Investigates:** parallel hypotheses ranked by confidence with evidence. Read access to code repos. Native catalog and on-call. ([product](https://rootly.com/ai-sre))
- **Remediates:**
  - It never auto-remediates without human sign-off.
  - Its workflow engine can run Ansible, `kubectl rollout undo` or Terraform behind an "Approve" button in Slack.
  - It describes a staged path: read-only insights, then advised actions, then approval-gated remediation, then guarded autonomy.
  - It promises no third-party training on customer data.
- **Claim (vendor):** 55% faster time to root cause on Sev1s in a pilot.

**Komodor (Klaudia)**
- **Scope:** Kubernetes-first. By July 2026 it also covered EC2 and ECS.
- **Architecture:** a multi-agent framework with more than 50 specialist agents. Customers can bring their own agents over MCP or OpenAPI. ([press release](https://www.globenewswire.com/news-release/2026/03/18/3258257/0/en/komodor-introduces-extensible-autonomous-multi-agent-architecture-for-ai-driven-site-reliability-engineering.html))
- **Memory and context:**
  - "Klaudia Memory" (Jul 2026) learns from past RCAs on its own.
  - "Klaudia.md" stores constraints that manifests can't show: failover policy, cost and licence-driven scaling limits, compliance rules. ([memory launch](https://komodor.com/blog/klaudia-memory-launch/))
- **Remediates:**
  - One-click remediation, self-healing policies, PRs, tickets and postmortems.
  - Its own guidance is that agents stay human-in-the-loop for execution through 2026, with action-class policies: pod restart yes, node drain no, network policy never. ([Komodor blog](https://komodor.com/learn/how-the-sre-role-is-changing-in-the-age-of-agentic-ai/))
- **Other:** reachable from Slack, Teams and IDEs. Launched an "Agentic Operations Platform" in Sep 2026 for building, governing and running custom agents.

**AWS DevOps Agent (docs now call it "AWS Ops Agent")**
- **Status:** GA on 31 Mar 2026, billed per second of agent work.
- **Scope:** AWS plus Azure and on-prem. Topology-aware. Code indexing. Custom skills scoped to agent types: triage, RCA, mitigation, evaluation.
- **Remediates:**
  - It cannot change infrastructure or deploy fixes. This is a deliberate safety choice.
  - Its output is mitigation plans, written as specs a human or a coding agent (such as Kiro) can implement.
- **Nov 2026 additions** (third-party report): a Sandbox (preview), a grader, replay and a "Fast agent". ([GA blog](https://aws.amazon.com/blogs/mt/announcing-general-availability-of-aws-devops-agent/), [InfoQ](https://www.infoq.com/news/2026/04/aws-devops-agent-ga/), [Nov roundup](https://servernewshub.com/aws-devops-agent-november-2026/))
- **Claims (vendor, from preview):** 94% RCA accuracy and 75% lower MTTR.

**Azure SRE Agent**
- **Status:** GA reported as 10 Mar 2026; one source disputes the GA label (?).
- **Run modes:**
  - ReadOnly, Review and Autonomous, set per response plan or scheduled task.
  - Review is the agent-level default, and only SRE Agent Administrators can approve.
  - Pitfalls:
    - Response plans default to Autonomous, and the quickstart plan runs autonomously on Sev0–2 alerts.
    - Review only gates Azure infrastructure writes. Email, Teams posts and external queries proceed on the agent's own judgement.
    - "Ask" rules on tools are ignored in Autonomous mode.
- **Hard limits:** deletes are blocked, and resource locks are honoured. ([run modes](https://learn.microsoft.com/en-us/azure/sre-agent/run-modes), [execute mitigations](https://learn.microsoft.com/en-us/azure/sre-agent/execute-mitigations))
- **Billing:** token-based "active flow".

**Google Cloud: Gemini Cloud Assist Investigations**
- **How it works:** Observations, then hypotheses, then a "Generate plan" button that produces a remediation plan (gcloud commands, Kubernetes manifests). It runs with the user's own credentials. ([docs](https://docs.cloud.google.com/cloud-assist/investigations))
- **Proactive agents** (Next '26, private preview) run as an agent identity and never modify the environment. To automate a fix, the customer wires Eventarc events to Cloud Run or Workflows themselves. ([event-driven tasks](https://docs.cloud.google.com/cloud-assist/proactive-agents-tasks))
- **Limits:** since Apr 2026 it requires Premium Support, and it no longer works inside VPC Service Controls perimeters. That is a notable regression for enterprises.

**Dynatrace Intelligence (Davis AI plus agentic; GA 28 Jan 2026)**
- **Investigates:** deterministic causal analysis over the Smartscape dependency graph and the Grail data store, with agentic AI on top. Dynatrace Assist replaces Davis CoPilot. ([platform](https://www.dynatrace.com/platform/artificial-intelligence/))
- **Remediates:**
  - Triage agents (Jul 2026). The "Autonomous SRE Agent" and Agent Builder were due in August; I have not confirmed they shipped (?).
  - It claims fix-and-verify, keeping "human approval where required".
  - Workflows hand off to ServiceNow and Ansible AAP with human approval gates. ([New Stack](https://thenewstack.io/beyond-automation-dynatrace-unveils-agentic-ai-that-fixes-problems-on-its-own/))

**New Relic: SRE Agent, renamed "Autopilot" in Jun 2026**
- **Investigates:** triage, iRCA, change tracking. Triggered from Slack, a SEV1, a deploy, or a schedule.
- **Remediates:** it recommends but does not act, and does not write to external systems. New Relic says it will not build an execution control plane and leaves that to ServiceNow, PagerDuty and Atlassian. ([docs](https://docs.newrelic.com/docs/agentic-ai/sre-agent/overview/), [TechTarget](https://www.techtarget.com/news/New-Relic-plans-to-expand-AI-agent-observability/857268/))
- **Limits:** 100 requests per hour per organisation.

**Grafana: Assistant Investigations**
- **Status:** GA in Grafana Cloud on 29 Jul 2026. Watcher agents went GA on 19 Oct 2026 and can launch investigations automatically.
- **Sift is deprecated:** no new Sift investigations from 1 Apr 2027. ([deprecation notice](https://grafana.com/whats-next/2026-12-18-sift-is-deprecated-new-investigations-stop-april-1-2027/))
- **Remediates:** no execution. Reports hand off to a coding agent.
- **Limits:** Cloud-only. Not available on self-managed Grafana. ([harness write-up](https://medium.com/grafana-labs/inside-the-harness-how-grafana-assistant-investigates-incidents-9a982b8ff01d))

**Elastic: "nightshift" AI SRE, plus Deductive AI**
- **nightshift** (Oct 2026, tech preview) has Context, Detection, Investigation and Remediation engines.
  - The Remediation engine picks an existing Elastic Workflow or connector and fills in its parameters. A human reviews the action and its parameters, or it auto-applies for well-understood classes.
  - Elastic's pattern: "Agent Builder reasons, Workflows execute deterministically." ([nightshift](https://www.elastic.co/observability-labs/blog/ai-sre-elastic-nightshift), [workflows](https://www.elastic.co/observability-labs/blog/aiops-remediation-elastic-worklfows))
- **Agent audit trail:** Elastic published a post on audit trails for its agents. ([blog](https://www.elastic.co/observability-labs/blog/ai-agent-observability-audit-trail))
- **Deductive AI acquisition** closed 24 Aug 2026, reported at up to $85M. Deductive built a code/telemetry/discussion knowledge graph and offered both self-hosted and SaaS. ([Nasdaq](https://www.nasdaq.com/press-release/elastic-completes-acquisition-deductive-ai-2026-08-24))

**Causely**
- **Approach:** a deterministic causal engine works out the diagnosis. The LLM writes only the remediation text.
- **Remediates:**
  - One-click "Automate Remediation", limited to resource contention: +50% CPU or memory, or +1 replica.
  - Blast-radius analysis and before/after deploy comparison, exposed over MCP.
  - Fix PRs through Open-Inspect, with a human reviewing. ([remediation docs](https://docs.causely.ai/in-action/suggested-remediation/))
- **Claim (vendor, self-published on arXiv):** 63% faster diagnosis and 60% fewer tokens.

**Ciroos**
- Multi-agent "AI SRE Teammate" with a knowledge graph built from history, the system of record and eBPF data.
- Alert normalisation and deduplication ("Signal Intelligence"). Supports MCP and A2A.
- SOC 2 Type II; works with 25+ identity providers; ITSM integrations. I found no evidence it executes remediation (?). ([May 2026 update](https://www.globenewswire.com/news-release/2026/05/12/3292904/0/en/ciroos-expands-ai-sre-capabilities-to-tame-complexity-and-noise-in-enterprise-operations.html))

**Smaller or changed players**
- **Parity** (YC S24): Kubernetes, read-only commands, Helm install. I found no news from 2026 (?). ([site](https://www.tryparity.com/))
- **Shoreline:** acquired by NVIDIA in Jun 2024 for a reported ~$100M. It is no longer sold, the GitHub organisation returns 404, and the Terraform provider is archived. ([SiliconANGLE](https://siliconangle.com/2024/06/19/nvidia-reportedly-acquires-incident-automation-startup-shoreline-100m/))
- **Robusta SaaS:** HolmesGPT plus "Classic" YAML playbooks (restart, rollback, scale). Offered as SaaS, in-VPC, or self-hosted with BYO LLM. Writes are opt-in. Now owned by Freshworks. ([docs](https://docs.robusta.dev/master/how-it-works/oss-vs-saas.html))
- **Kubiya:**
  - "Deterministic execution" claims, OPA policies, MicroVM workers, human-in-the-loop approvals, autonomy tiers A0–A3.
  - Independent reviewers call the determinism claims unverified. ([docs](https://docs.kubiya.ai/core-concepts/agents))
- **StackGen Aiden:**
  - Autonomous Operations Factory (Sep 2026). Aiden World Model GA on 30 Nov 2026.
  - Policies, approvals, audit and an "Autonomy Index". Works with any frontier model.
  - Its State of Reliability 2026 report counts at least 9 cases of agents taking destructive actions on production. ([press release](https://www.prnewswire.com/news-releases/stackgen-launches-aiden-world-model-giving-ai-sre-agents-the-enterprise-context-they-need-302952412.html))
- **Red Hat AAP 2.6/2.7** is not an AI SRE vendor but matters as a pattern. It ships an Automation orchestrator (built on Temporal) with AI agent steps, human review gates (a timeout counts as a failure, not an approval), and an AAP MCP server. Through that server the AI can only search and launch pre-approved job templates, and it has no SSH access. This is almost exactly our actuator model. ([Red Hat](https://www.redhat.com/en/technologies/management/ansible/ai-automation), [Red Hat Developer](https://developers.redhat.com/articles/2026/09/05/building-an-ai-driven-aiops-workflow-with-red-hat-ansible-automation-platform))

**Market context**
- Gartner published its first Market Guide for AI SRE Tooling on 26 Jan 2026. It forecasts that 85% of enterprises will use AI SRE tooling by 2029, up from under 5% in 2025.
- It warns that tools focused only on operations make teams better at reactive fixing, not at reliability.
- It says to require that autonomous actions can be explained.
- It predicts 90% of organisations will have an AI-caused outage by 2029.
- Source: [NeuBird reprint](https://neubird.ai/nr/gartner-ai-sre-market-guide-2026.pdf).

---

## Part B: Feature matrix

Legend: ● yes / GA; ◐ partial, preview or only via workflows; ○ no; ? unverified. "Ours" is the current design, not what is built today.

| Capability | Resolve | Cleric | Traversal | Datadog Bits | PagerDuty Paige | incident.io | Rootly | Komodor | AWS DevOps Agent | Azure SRE Agent | Dynatrace | Ours |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| RCA | ● | ● | ● (causal) | ● | ● | ● | ● | ● (K8s) | ● | ● | ● (causal) | ● (HolmesGPT) |
| Change correlation (deploy/config/flags) | ● | ● (post-deploy checks) | ● | ● | ● | ● | ● | ● | ● | ● | ● | ◐ |
| Topology / service graph | ● | ? | ● (world model) | ● | ◐ (Labs) | ◐ | ● (catalog) | ● | ● | ◐ | ● (Smartscape) | ○ |
| Code-aware RCA / fix PRs | ● | ● (PRs) | ◐ | ● (Dev Agent) | ◐ | ● (PRs) | ◐ | ● (PRs) | ● (specs) | ◐ | ◐ | ○ |
| Historical incident memory | ● | ● | ● | ◐ | ● | ● | ● | ● | ◐ | ◐ | ◐ | ○ |
| Runbook ingestion | ● | ● | ? | ◐ | ● | ◐ | ● | ● (Klaudia.md) | ● (skills) | ● | ◐ | ● (skills) |
| Remediation execution | ● (policy-gated) | ◐ (PR) | ○ | ◐ (workflows) | ● (runbooks) | ○ (PR) | ◐ (workflows) | ● | ○ | ● | ◐ (workflows) | ● (actuator) |
| Approval workflow | ● | ● (PR review) | n/a | ◐ | ● | ● (PR) | ● (Slack) | ● | n/a | ● (admins only) | ◐ | ● (signed, single-use) |
| Autonomy levels | ● | ◐ | ○ | ○ | ◐ | ○ | ◐ (staged) | ● (policies) | ○ | ● (3 modes) | ◐ | ● (5 levels + graduation) |
| Postmortem generation | ? | ○ | ◐ | ● | ● | ● | ● | ● | ● (reports) | ◐ | ◐ | ○ |
| Proactive detection | ◐ | ● (change checks) | ● | ◐ | ◐ | ○ | ◐ | ● | ● | ● (scheduled) | ● | ○ |
| ITSM integration | ? | ? | ◐ | ◐ (preview) | ● | ◐ | ● | ● | ◐ | ◐ | ● (ServiceNow) | ○ |
| Chat | Slack | Slack | Slack | Slack | Slack/Teams | Slack | Slack/Teams | Slack/Teams | Slack | Teams | Teams/Slack | Mattermost only |
| Self-hosted / VPC | ◐ (satellite) | ? | ● (BYOC/on-prem) | ○ | ◐ (runner) | ○ | ○ | ◐ (in-cluster agent) | ○ | ○ | ◐ (Managed) | ● |
| BYO LLM | ○ (own model) | ? | ● | ○ | ○ | ○ | ? | ? | ○ | ○ | ○ | ● |
| SOC 2 | ● | ? | ● | ● | ● | ● | ● | ● | ● (AWS) | ● (MS) | ● | n/a (customer-run) |
| Eval / accuracy reporting | ● (SRE-1 bench) | ● (self-reported) | ● (ORCA-bench) | ◐ (internal) | ○ | ○ | ◐ | ○ | ● (grader/replay) | ○ | ○ | ● (signed eval gate) |

---

## Part C: What an enterprise needs from an agent that remediates

The two primary references here are [OWASP Top 10 for Agentic Applications 2026](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/) (ASI01 goal hijack, ASI02 tool misuse, ASI03 identity and privilege abuse, ASI06 memory poisoning, ASI08 cascading failures, ASI09 human-agent trust exploitation) and NIST.

1. **Identity and RBAC**
   - The agent and the actuator each need their own non-human identity, with short-lived, task-scoped credentials.
   - Approval should be tied to a specific action, a specific target and that short-lived identity. A blanket "approve" is not enough.
   - NCCoE's concept paper ([agent identity and authorization](https://csrc.nist.gov/pubs/other/2026/02/05/accelerating-the-adoption-of-software-and-ai-agent/ipd)) points to OAuth, OIDC and SPIFFE, least privilege, just-in-time access and approvals on each action.
   - The approver's role should come from the identity provider (IdP), not from a static list in chat.
   - Separation of duties: the person who proposes or raises the incident should not be the only approver for high-risk classes.
2. **SSO/SCIM**
   - OIDC/SAML for the UI and API, and SCIM to de-provision approvers.
   - Today approval is by Mattermost account ID. An enterprise will want approvers mapped to IdP groups, synced over SCIM, with revocation taking effect immediately.
3. **Policy-as-code**
   - Put the catalog ceiling and host narrowing into OPA/Rego or Cedar, so a policy decision is returned and recorded with each action.
   - Use Kyverno or Gatekeeper as a second line of defence at the cluster. Straiker's ransomware demo was stopped only by admission policy plus least-privilege RBAC. ([Straiker](https://www.straiker.ai/blog/ai-sre-agent-prompt-injection-kubernetes-ransomware))
   - Kubiya, Red Hat AAP and Azure (hard delete block, resource locks honoured) all ship this kind of hard deny.
4. **Blast-radius limits**
   - Cap targets per action, per service, per day and fleet-wide.
   - Concurrency of one per service.
   - A global kill switch.
   - "Never" classes: deletes, network policy, IAM, data stores.
5. **Change management**
   - Create, or attach to, a ServiceNow or Jira change. Standard changes can be pre-approved; normal and emergency changes need CAB approval.
   - Respect change windows and freeze calendars. AWS Systems Manager Change Manager does this with change templates and a change calendar; the AAP CVE demo gates on a valid ticket, a maintenance window and a rollback plan.
   - Write the outcome back to the change record.
6. **Dry-run / plan diff**
   - Run Ansible `--check --diff` or `terraform plan`, put the diff on the approval card, and sign it.
   - Approval should cover the exact diff, not a description of it. Our signed card is a natural place for this.
7. **Canary / progressive remediation**
   - Apply to one host or pod first, check the postcondition, then widen.
   - Argo Rollouts AnalysisTemplates and Flagger provide metric-gated progression with automatic abort. Use them for rollbacks rather than raw image pins where possible.
   - StackStorm and Rundeck support staged runs with "inquiry" pauses.
8. **Automatic rollback / undo**
   - Every catalog entry should declare an inverse action, or state that it has none.
   - Our "postcondition failed, no retry" rule should branch into either an automatic inverse (for reversible classes) or an immediate escalation.
9. **Idempotency**
   - Use idempotency keys per action and Kubernetes-operator-style reconcile semantics.
   - Make sure a replayed approval cannot run the action twice. Our single-use signature plus ledger `started` entry already covers this; make it a required test.
10. **Audit and tamper-evidence**
    - Use an append-only, hash-chained ledger or WORM storage, exportable to a SIEM.
    - Record the full chain: alert, then evidence (tool calls with their outputs), then proposal, then policy decision, then approver identity, then diff, then result.
    - Postmortem formats now need fields for agent tool traces and delegated scope ([Traversaal](https://traversaal.ai/blog/ai-agent-incident-postmortem-missing-deliverable-production-failure)).
11. **Secrets**
    - The LLM never sees credentials. The actuator fetches secrets just in time from Vault, AWS Secrets Manager or a CSI driver.
    - Redact before the prompt. Robusta, for example, redacts sensitive data.
12. **Prompt-injection defence**
    - Treat alert text, logs and tool outputs as hostile input. Published 2026 results:
      - LogJack: 6 of 8 models ran an injected remote-code-execution payload.
      - Context-stitching attacks across multiple log lines succeeded 76% of the time.
      - Cloud guardrails caught almost none (Azure Prompt Shield 1 of 32; GCP Model Armor 0). ([Poisoning the Watchtower](https://arxiv.org/html/2605.24421v1), [LogInject](https://arxiv.org/html/2607.14493))
    - The defence that holds is architectural: the model cannot act on what it reads. Our propose-only design plus deterministic actuator is exactly that.
    - Additions worth making:
      - Spotlighting/delimiting untrusted content.
      - Structured proposals validated against the catalog schema.
      - Rejecting any parameter that is not in the evidence.
      - An injection corpus in the eval gate.
      - Showing the approver the evidence, not only the model's summary (this addresses ASI09).
13. **Memory**
    - If we add incident memory, it must be provenance-tagged and reviewable, because memory poisoning is ASI06.
    - incident.io's Skills-in-repo and Komodor's Klaudia.md show the reviewable approach.
14. **Multi-tenancy**
    - Per-product signature domains already exist.
    - Still needed: per-tenant LLM keys, data isolation, per-tenant budgets and separate audit streams.
15. **HA and scale**
    - Run the actuator active/passive with leader election, or use a durable workflow engine (AAP's orchestrator is built on Temporal).
    - Approvals must survive restarts, and a timeout must count as a denial.
    - Queue alert storms and deduplicate them.
16. **Observability of the agent itself**
    - Emit OTel GenAI spans (`invoke_agent`, `execute_tool`).
    - These conventions are still at Development status as of Dec 2026, with v0.1.0 in a standalone repo, so pin a version. ([semantic-conventions-genai](https://github.com/open-telemetry/semantic-conventions-genai))
    - Enforce token and cost budgets per investigation and per tenant. One reported agent burned $4.2k in 63 hours.
    - Metrics to track: approval rate, time to approve, postcondition pass rate, false-RCA rate.
17. **Evaluation and regression gating**
    - Our signed replay gate is ahead of the market. Only AWS (grader plus replay) and Resolve have anything comparable.
    - Public benchmarks set expectations:
      - ITBench-AA: the best model scores 47–56% on diagnosis alone. ([HF blog](https://huggingface.co/blog/ibm-research/itbench-aa))
      - Microsoft's AIOpsLab: mitigation peaks at about 54.5%.
    - Add RCA precision/recall, proposal-safety (the model proposes a "never" action, or an action outside the catalog) and injection cases.
18. **Human-in-the-loop UX**
    - Show evidence, the diff, blast radius, the rollback plan and confidence.
    - Have one-click deny and a delegated escalation path.
    - Avoid approval fatigue, which PagerDuty also warns about.
    - Support Slack and Teams, not only Mattermost.
19. **Compliance**
    - **SOC 2 / ISO 27001:** we need control mappings and evidence exports for customers who run it themselves.
    - **ISO/IEC 42001** (AI management system) is increasingly requested (?).
    - **EU AI Act:** the Digital Omnibus (Reg. 2026/1744) moved Annex III high-risk obligations to 2 Dec 2027. Annex III covers safety components in the management of critical infrastructure.
      - An SRE agent that remediates digital infrastructure could plausibly count as high-risk for some deployers (banks, utilities); legal review is needed (?).
      - If it does, Articles 9–15 apply: risk management, logging, human oversight, accuracy and robustness, plus Article 73 incident reporting (2 days for serious disruption of critical infrastructure).
      - Article 50 transparency obligations have applied since Aug 2026.
      - Our audit ledger, human approval and eval gate map directly onto Articles 12, 14 and 15. ([CSA note](https://labs.cloudsecurityalliance.org/research/csa-research-note-eu-ai-act-omnibus-vii-deadline-delay-20260/))
20. **Google SRE practice**
    - Mitigate first, find the root cause later.
    - Prefer a small set of generic, well-tested mitigations (rollback, drain, scale up, feature-flag off, isolate) over custom fixes.
    - Treat automation itself as a source of outages, and rate-limit it.
    - Our catalog-of-mitigations approach follows this. A feature-flag kill and traffic drain/failover should be added to the catalog.

---

## Part D: Market patterns and where we can win

**Already table stakes in 2026**
- Autonomous investigation that starts when the alert fires.
- Change and deploy correlation, plus a service graph.
- Slack and Teams interaction.
- Memory of past incidents.
- Fix PRs for code-level causes.
- MCP in and out.
- Postmortem and status drafting.
- Approval-gated remediation through existing automation: PagerDuty runbooks, Rootly or Elastic workflows, AAP.
- SOC 2 and HIPAA.
- Per-investigation pricing.

**Where the market is heading**
- Multi-agent specialists (Komodor, Ciroos, StackGen, Gartner).
- Causal and deterministic engines under the LLM to reduce hallucinated RCA (Traversal, Causely, Dynatrace).
- Agents on primary on-call (Resolve).
- Proactive watchers (Grafana, Google, Cleric's change checks).
- Purpose-trained RCA models (Resolve SRE-1).

**Where vendors are weak**
- **Unverified accuracy.** Vendors claim 82–95% accuracy, while public benchmarks show 20–56% and AIOpsLab mitigation peaks at about 54.5%.
- **Black boxes.** Trust depends on vendor-internal monitors (Cleric's resolution monitor, Resolve's own benchmark).
- **Approval is often coarse.**
  - Azure's Review mode gates only infrastructure writes; "Ask" is ignored in Autonomous mode; quickstart plans default to autonomous on Sev0–2.
  - Approvals are rarely bound to an exact diff or a single use.
- **Execution is outsourced.** AWS, Google, New Relic and Grafana don't execute at all.
- **Data control is limited.** Few offer true self-hosting with BYO LLM. Traversal's BYOC is AWS-only and keeps auth outside the boundary. Google dropped VPC Service Controls support. Grafana's investigations are Cloud-only.
- **Agent-caused incidents are growing and rarely get a postmortem.** StackGen counts at least 9 destructive cases. ([cloudandsre](https://cloudandsre.com/blog/postmortems-for-agent-caused-incidents/))
- **Prompt injection through telemetry is an open problem** for any agent that holds write tools.

**Where an open, self-hosted, auditable agent can win**
1. **Provable safety.** Propose-only LLM, a deterministic catalog actuator, and signed, single-use approvals bound to the action, plus a hash-chained ledger. This is the architectural answer to OWASP ASI01/02/09 and the log-injection research. Market it with a published threat model and red-team results.
2. **Graduated autonomy based on evidence.** Moving from APPROVE to AUTO-NOTIFY using audit statistics is ahead of Azure's three static modes and PagerDuty's "coming soon".
3. **A public, signed eval gate.** Ship an open benchmark harness (ITBench and ORCA-style replays) plus a customer-private frozen-incident suite. "Show your RCA accuracy on your incidents before you deploy" is a strong answer to black-box claims.
4. **Full sovereignty.** Air-gapped, BYO LLM (including open-weight models, since Gemma-class models score about 37% on ITBench-AA at $0.14 per task), any cloud. This suits regulated EU and finance customers facing AI Act obligations from Dec 2027.
5. **Fitting existing automation.** Ansible, AAP, Rundeck, Argo Rollouts and SSM as actuator backends, with ServiceNow change records. That matches how Red Hat, Dynatrace and PagerDuty already structure governed execution.

**Gaps to close to compete** (the "○" cells in the matrix, in priority order):
- Topology and change graph, including feature flags.
- Reviewable incident memory.
- Fix PRs for code-level causes.
- ITSM change integration.
- Slack and Teams.
- Postmortem generation.
- Proactive or watcher triggers.
- Dry-run diffs on the approval card.
- Progressive rollout with automatic inverse actions.
- OPA/Cedar policy decisions in the ledger.
- IdP/SCIM approver roles.
- OTel GenAI telemetry with token budgets.
- A plan for the HolmesGPT upstream risk now that it is under Freshworks: track it, contribute, keep a fork-ready abstraction.

**Caveats on the evidence**
- Several dates and figures above (Paige GA on 3 Nov, SRE-1 numbers, Grafana and Dynatrace timelines, the AWS rename) come from search summaries of 2026 sources. Re-check the primary pages before quoting them externally.
- Cells marked "?" are unverified.
