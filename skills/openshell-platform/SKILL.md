---
name: openshell-platform
description: "An OpenShell control-plane component on Kubernetes or OpenShift has no available replica: the gateway, the agent-sandbox controller or the sandbox router, or the observer cannot read OpenShell (OpenShellComponentDown, OpenShellUnreachable)."
---

# openshell-platform

## Goal
Find which component is down and why, and request one rollout restart only when that component's Deployment is confirmed unhealthy.

## What each one owns
- **The gateway** (a Deployment in the gateway namespace): authentication, workspaces, policy and the sandbox lifecycle (create, start, stop, delete). It creates each sandbox's supervisor pod (`os-supervisor-*`). Rolling it interrupts every sandbox.
- **The agent-sandbox controller** (`agents.x-k8s.io`): turns each Sandbox object into its workload pod (`<workspace>--<name>`). Without it no new workload pod is scheduled.
- **The sandbox router**: routes traffic to sandbox services.

## Workflow
The alert's labels name the component: `namespace`, `deployment` and `role`.
1. `kubernetes_jq_query` the Deployment: `spec.replicas`, `status.availableReplicas`, `status.conditions`. Quote them.
2. `kubernetes_tabular_query` its pods in that namespace: phase, restarts, waiting reason. For a crashing pod, `fetch_pod_logs` (previous container too) and quote the error.
3. Events: `kubernetes_jq_query` Events in that namespace for the pods (FailedScheduling, image pull, OOMKilled, probe failures). Quote them.
4. Gateway only: `execute_prometheus_instant_query` `openshell_server_supervisor_sessions` and `count(kube_pod_status_phase{phase="Running",pod=~"os-supervisor-.*"})` in its namespace: how many sandboxes depend on it.
5. A node problem is a node read only. Never cordon or drain.

## Write
When the Deployment is confirmed to have no available replica and the cause is not configuration, a missing secret or an image that cannot be pulled, request once with `run_kubectl_command`:
`rollout restart deployment/<deployment> -n <namespace>`. Say that a gateway rollout interrupts every sandbox. An approver decides on a card; nothing runs before that. Never patch a Deployment, a Sandbox or a policy.

## Synthesize Findings
- **Summary:** which component is down, in one line.
- **Diagnosis:** the quoted replicas, pod state, events and log lines, each marked confirmed.
- **Impact:** which sandboxes are affected.
- **Root-cause fix:** what a human must change when a restart will not help (image, quota, secret, node).
- **Could not verify:** what the tools did not return.
