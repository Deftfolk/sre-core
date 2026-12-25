# Research notes (2026-12-24)

These are the research notes behind `docs/REMEDIATION-ROADMAP.md`. They are a snapshot of what was true on
2026-12-24. Vendor figures are the vendors' own claims unless marked otherwise.

| Note | What it covers |
|---|---|
| [01-code-audit.md](01-code-audit.md) | sre-core's remediation path step by step, `CONTRACT.md` against the code, platform lock-ins, enterprise gaps |
| [02-holmesgpt.md](02-holmesgpt.md) | HolmesGPT releases, upstream remediation and approval, toolsets, architecture, weaknesses, what to rely on |
| [03-holmesgpt-after-acquisition.md](03-holmesgpt-after-acquisition.md) | Project activity and governance since Freshworks acquired Robusta |
| [04-neubird.md](04-neubird.md) | NeuBird: capabilities, remediation claims vs evidence, integrations, pricing, weaknesses, a feature checklist |
| [05-market-and-enterprise-requirements.md](05-market-and-enterprise-requirements.md) | About 20 AI SRE vendors, a feature matrix, what an enterprise needs from an agent that remediates |
| [06-temporal.md](06-temporal.md) | Temporal for SRE/AIOps alongside HolmesGPT: what it would replace, AAP's Temporal-based orchestrator, recommendation |
| [07-awx-aap-executor.md](07-awx-aap-executor.md) | AWX/AAP as the governed executor: project status, capabilities mapped to sre-core, HolmesGPT wiring, alternatives |
| [08-glue-and-guardrails.md](08-glue-and-guardrails.md) | Off-the-shelf tools for redaction, intake, chat, policy, secrets, memory, evals, telemetry, deploy |
| [09-mattermost.md](09-mattermost.md) | Mattermost as the platform layer: editions in 2026, Playbooks, buttons as approvals, the Agents plugin as HolmesGPT front end |
| [10-temporal-deep-read.md](10-temporal-deep-read.md) | Temporal read in depth: the durability machinery it replaces in sre-core, AI-agent patterns (approval, entity, Nexus agent gateway), footprint, costs — supersedes 06 |
| [11-audit-architecture.md](11-audit-architecture.md) | Independent audit: components, multi-product readiness, Kubernetes path, operability, docs vs code |
| [12-audit-functional.md](12-audit-functional.md) | Independent audit: the real investigation and remediation paths traced in code, failure modes, test reality |
| [13-audit-security.md](13-audit-security.md) | Independent adversarial security audit: approval bypasses, credential exposure, injection |
