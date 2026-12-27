---
name: openshell-platform
description: The gateway or the sandbox controller is down, or a sandbox pod is stuck in the gateway's bootstrap gate. Read both control planes. Do not apply a Sandbox and do not start a sandbox (OpenShellUnreachable, GatewayNotReady, SandboxControllerDown).
---

# openshell-platform

## Goal
Decide which control plane is down. The gateway and the sandbox controller are different. Fixing one does not fix the other, and neither fix is a Sandbox manifest.

## What each one owns
The gateway is the control plane for a sandbox: authentication, the workspace, policy, and the lifecycle verbs create, stop, start, and delete. Its start creates the supervisor pod and the bootstrap secret, then lets the controller schedule the workload. The gateway command line does not start or stop the gateway process. Rolling the gateway Deployment restarts that process and drops every sandbox that depends on it.
The sandbox controller watches the Sandbox object and creates the workload pod. `spec.operatingMode: Suspended` means it creates no pod. `Running` means it creates the pod. It does not create the supervisor or the bootstrap secret. If the controller has no ready replicas, a gateway start still leaves the workload unscheduled.

## Workflow
The gateway Deployment is the alert labels `gateway_namespace` and `gateway_name`. The controller Deployment is `controller_namespace` and `controller_name`. Sandboxes are in `sandbox_namespace`. Ignore the label `namespace`.
1. `resources_get` both Deployments (`apiVersion` `apps/v1`, `kind` `Deployment`). Healthy means `status.readyReplicas` equals `spec.replicas` and both are at least 1. Quote the numbers.
2. `resources_list` `apiVersion` `agents.x-k8s.io/v1beta1`, `kind` `Sandbox`, in `sandbox_namespace`. For each, quote `metadata.name`, the label `openshell.ai/sandbox-name`, `spec.operatingMode`, and the Ready condition.
3. `pods_list` in that namespace. A workload pod with scheduling gate `openshell.ai/bootstrap`, or a Sandbox annotation `openshell.ai/sandbox-runtime-bootstrap-phase`, means the gateway generation has not finished. The controller is waiting. A missing bootstrap secret is the same condition. Do not apply a Sandbox to clear it.
4. A supervisor pod is the one labeled `openshell.ai/boundary-role=supervisor`. No supervisor for a sandbox whose operating mode is `Running` means the gateway has not started that generation.
5. `prometheus_query` the platform metric when that tool exists. `alertmanager_firing_alerts` and `alertmanager_silences` show whether the firing alert is silenced. Quote them.
6. A node problem is `resources_get` kind `Node`. Do not cordon a node.
7. A log line containing `DENIED` is a policy decision. Do not recommend a sandbox start and do not write a policy. Quote the line.
8. Do not call `resources_create_or_update`. A sandbox start does not repair a gateway or a controller.
9. When the gateway Deployment is not healthy, request `kubectl rollout restart deployment/<gateway_name> -n <gateway_namespace>` once with your write tool. When the controller Deployment is not healthy, request the same for `controller_name` in `controller_namespace`. Do not request either when that Deployment is healthy. A gateway rollout interrupts every sandbox. An approver decides; nothing runs before that.

## Synthesize Findings
- **Summary:** which control plane is down, or that a sandbox is stuck between them.
- **Diagnosis:** quote the two Deployments and any stuck pod. Mark each `confirmed`.
- **Impact:** every sandbox behind that gateway or that controller, in plain words.
- **Immediate mitigation (for a human):** a gateway with no ready replicas is a rollout of that gateway Deployment, and it interrupts every sandbox. A controller with no ready replicas is a rollout of that controller. A stuck bootstrap gate is a gateway lifecycle problem, not a manifest. You did not do any of these.
- **Root-cause fix:** why that Deployment lost its replicas, or why the gateway generation did not finish.
- **Could not verify:** anything the tools did not return.

## Recommended Remediation Steps
Request a rollout restart only for the Deployment you confirmed is not healthy. A denial or a node has no write. Never say you restarted the platform unless the approval came back and the rollout ran.
