---
name: sandbox-remediation
description: One sandbox is stopped while its gateway and controller are ready. Recommend the gateway start for a human. Do not apply a Sandbox manifest (SandboxSuspended).
---

# sandbox-remediation

## Goal
Decide whether one sandbox is stopped and both control planes are ready. The fix is the gateway start, which a human runs (`openshell sandbox start`); it is not a cluster write you can request. Do not apply a Sandbox object.

Call `resources_list` and `resources_get` before any written answer. Do not reprint this skill. A written answer before those reads is a failed investigation.

## Workflow
The namespace is the alert label `sandbox_namespace`. The sandbox short name is the alert label `sandbox`. Ignore the label `namespace`. The gateway Deployment is `gateway_namespace` and `gateway_name`. The controller Deployment is `controller_namespace` and `controller_name`. The workspace is the label `workspace`.
1. `resources_get` with `apiVersion` exactly `agents.x-k8s.io/v1beta1` and `kind` exactly `Sandbox`. The namespace is `sandbox_namespace`. The object name is not the short name: `resources_list` that same `apiVersion` and `kind` in that namespace and choose the item whose label `openshell.ai/sandbox-name` equals `sandbox`. There is no `openshell.ai` API group. Quote `spec.operatingMode`, the Ready condition, and `openshell.ai/sandbox-runtime-bootstrap-phase` if it is set.
2. `resources_get` each Deployment (`apiVersion` `apps/v1`, `kind` `Deployment`). Healthy means `status.readyReplicas` equals `spec.replicas` and both are at least 1. If a label is missing, say so under Could not verify.
3. `pods_list` in `sandbox_namespace`. If the workload pod has scheduling gate `openshell.ai/bootstrap`, or the Sandbox has a bootstrap-phase annotation, a start is not the fix. The controller is waiting because the gateway generation has not finished. A Sandbox manifest does not finish it.
4. If the gateway or the controller is not healthy, fetch `openshell-platform` and follow it.
5. When the tools exist, `prometheus_query` `sre_sandbox_ready` for this sandbox and `alertmanager_firing_alerts` for the firing alert. A silence from `alertmanager_silences` is a human decision: say so. When `spec.operatingMode` is `Suspended`, both Deployments are healthy, and step 3 found no unfinished generation, the fix is `openshell sandbox start <sandbox> --workspace <workspace>` for a human, quoting the operating mode and the two ready replica counts. The gateway starts the sandbox only if its own phase is Stopped, Completed, or Error.
6. Do not call `resources_create_or_update`, `resources_scale`, `resources_delete`, `pods_delete`, `pods_exec`, or `pods_run`, and do not request a write for a Sandbox. A Server-Side Apply that sets only `spec.operatingMode` changes the runtime generation. The gateway suspends the boundary, and the controller's new pod never receives the bootstrap secret.
7. If `operatingMode` is `Running` or the Ready condition is true, a start is not the fix. Start is not a restart.

## Synthesize Findings
- **Summary:** which sandbox is stopped, and whether the gateway and the controller are ready.
- **Diagnosis:** quote the Sandbox and the two Deployments. Mark each `confirmed`.
- **Impact:** the agent in that sandbox is not running. Name the other sandboxes that are still Ready.
- **Immediate mitigation (for a human):** the gateway start command above. You did not start it. Do not paste a Sandbox manifest.
- **Root-cause fix:** why it was stopped. Starting it does not change that decision. A gateway or controller with no ready replicas is `openshell-platform`, not a sandbox start.
- **Could not verify:** anything the tools did not return.

## Recommended Remediation Steps
Recommend the gateway start only when step 5 is true. Never say the sandbox is running again. Never request a cluster write for a Sandbox.
