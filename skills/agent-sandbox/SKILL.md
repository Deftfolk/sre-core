---
name: agent-sandbox
description: A sandbox is unhealthy and the cause is not yet known. Separate a stopped sandbox, a platform fault, a stuck gateway generation, a policy denial, and a failing process inside a Ready sandbox (SandboxNotReady, SandboxRestarting, SandboxPolicyDenials, OpenShellUnreachable).
---

# agent-sandbox

## Goal
Decide which of the four cases this is, then follow that case. Do not apply a Sandbox object.

## Workflow
The namespace is the alert label `sandbox_namespace`. The short name is the label `sandbox`. Ignore the label `namespace`. The gateway Deployment is `gateway_namespace` and `gateway_name`. The controller Deployment is `controller_namespace` and `controller_name`.
1. `resources_get` the gateway Deployment and the controller Deployment (`apiVersion` `apps/v1`, `kind` `Deployment`). Healthy means `status.readyReplicas` equals `spec.replicas` and both are at least 1.
2. If either Deployment is not healthy, fetch `openshell-platform` and follow it. Stop. A sandbox start does not repair the platform.
3. `resources_list` and `resources_get` use `apiVersion` exactly `agents.x-k8s.io/v1beta1` and `kind` exactly `Sandbox`. There is no `openshell.ai` API group. The namespace is `sandbox_namespace`. Choose the item whose label `openshell.ai/sandbox-name` equals `sandbox`. Quote `spec.operatingMode`, the Ready condition, and any `openshell.ai/sandbox-runtime-bootstrap-phase` annotation.
4. `pods_list` in that namespace. Quote a scheduling gate, and `pods_log` the supervisor pod labeled `openshell.ai/boundary-role=supervisor` when one exists. A line with `DENIED` names a host, port, method, or path the policy refused.
5. Choose one case:
   - `operatingMode` is `Suspended`, both Deployments are healthy, and there is no bootstrap-phase annotation and no `openshell.ai/bootstrap` scheduling gate: fetch `sandbox-remediation` and follow it.
   - The pod has scheduling gate `openshell.ai/bootstrap`, or the bootstrap-phase annotation is set: the gateway generation is unfinished. The controller is waiting on the gateway. Do not propose a start and do not apply a Sandbox.
   - A `DENIED` line is the failure: the policy refused that destination. Starting the sandbox does not change the policy. Do not propose a start.
   - `operatingMode` is `Running`, the Ready condition is true, and a container in the workload pod is failing: the agent process is the fault. Quote `pods_log` for the container named `agent`. Do not propose a start. Start is not a restart of a Ready sandbox.

## Synthesize Findings
- **Summary:** which of the four cases it is.
- **Diagnosis:** quote the Sandbox, the Deployments, and the log line you used. Mark each `confirmed`.
- **Impact:** which agent stops, and whether the other sandboxes are still Ready.
- **Immediate mitigation (for a human):** the case's next step. You never run it. A stopped sandbox is a gateway start an approver allows. A denial is a policy change. A platform fault is the Deployment named by `openshell-platform`.
- **Root-cause fix:** why it reached this case.
- **Could not verify:** anything the tools did not return.

## Recommended Remediation Steps
Follow the one case you confirmed. Do not call `resources_create_or_update` or any other cluster write. Never say the sandbox was started.
