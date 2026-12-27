---
name: agent-sandbox
description: "An OpenShell sandbox on Kubernetes or OpenShift is not Ready, or its pods crash-loop or stay Pending (SandboxNotReady, SandboxPodCrashLooping, SandboxPodPending, SandboxRestarting, SandboxPolicyDenials)."
---

# agent-sandbox

## Goal
Find why a sandbox is not working: stopped or suspended on purpose, its workload pod failing, its supervisor missing, or the platform under it down.

## Workflow
The alert names the sandbox (`sandbox`, `workspace`) or the pod (`namespace`, `pod`). A workload pod is `<workspace>--<name>`; its supervisor is an `os-supervisor-*` pod in the same namespace.
1. `kubernetes_jq_query` the Sandbox (`sandboxes.agents.x-k8s.io`) in the sandbox namespace: `spec.operatingMode` and the Ready condition. `Suspended` or `Stopped` means it was stopped: go to the skill `sandbox-remediation`.
2. `kubernetes_tabular_query` the workload pod and its supervisor: phase, restarts, waiting reason, scheduling gates. A gate `openshell.ai/bootstrap` means the gateway has not finished that sandbox: check the gateway (skill `openshell-platform`).
3. Crash-looping: `fetch_pod_logs` the current and previous container. Quote the error. A line containing `DENIED` is a sandbox policy decision, not a crash: quote it, never edit a policy.
4. Pending: `kubernetes_jq_query` Events for the pod (FailedScheduling, quota, PVC binding). Quote them.
5. Check the platform: the gateway and agent-sandbox controller Deployments have available replicas.

## Write
Only for a workload pod that is stuck (CrashLoopBackOff on a transient error, or Pending after its cause was cleared) while its Sandbox is Running and the platform is healthy, request once with `run_kubectl_command`: `delete pod <pod> -n <namespace>`. The controller recreates it. Never delete a supervisor pod, a Sandbox or a PVC, and never patch `spec.operatingMode`.

## Synthesize Findings
- **Summary**, **Diagnosis** (quoted state, logs, events), **Impact**, **Root-cause fix** for a human, **Could not verify**.
