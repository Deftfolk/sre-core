---
name: sandbox-remediation
description: "An OpenShell sandbox is stopped or suspended (its Sandbox operating mode is not Running, or its phase is Stopped). Starting it is an OpenShell lifecycle operation a human runs; never patch the Sandbox (SandboxSuspended, SandboxNotReady when stopped)."
---

# sandbox-remediation

## Goal
Confirm the sandbox is stopped rather than broken, and tell a human exactly how to start it.

## Why not a manifest
Starting a sandbox goes through the OpenShell gateway: it creates the supervisor, the bootstrap secret and the network policy, then the agent-sandbox controller creates the workload pod. Patching `spec.operatingMode` skips the gateway: the new pod never gets its bootstrap secret. So this is not a kubectl write.

## Workflow
1. `kubernetes_jq_query` the Sandbox: `spec.operatingMode`, the Ready condition, and the labels `openshell.ai/sandbox-name` and workspace. Quote them.
2. Confirm the platform is healthy: the gateway and agent-sandbox controller Deployments have available replicas. If not, the fix is there (skill `openshell-platform`), not a start.
3. `kubernetes_tabular_query` the namespace for that sandbox's supervisor (`os-supervisor-*`) and workload pod (`<workspace>--<name>`): none is expected while it is stopped.
4. `execute_prometheus_range_query` the readiness metric over the last hours: when it stopped.

## Recommendation (for a human)
`openshell sandbox start <name> --workspace <workspace>` against this gateway, only when the gateway phase is Stopped, Completed or Error. Do not request a write tool call for it.

## Synthesize Findings
- **Summary**, **Diagnosis** (quoted operating mode and platform state), **Impact**, **Recommendation**, **Could not verify**.
