---
name: openshell-relay
description: "The OpenShell gateway's relay to sandbox supervisors is failing: no supervisor sessions while supervisors run, relay opens rejected, or relay channels expiring (OpenShellSupervisorSessionsLost, OpenShellRelayRejections, OpenShellRelayExpired)."
---

# openshell-relay

## Goal
Find why the gateway cannot reach sandbox supervisors, which breaks exec, logs, uploads and service traffic to sandboxes.

## Workflow
The gateway's own metrics are `openshell_server_*` in the gateway namespace.
1. `execute_prometheus_range_query` over the last hour: `openshell_server_supervisor_sessions`, `openshell_server_relay_pending` against `openshell_server_relay_pending_capacity`, and `rate(openshell_server_relay_rejected_total[5m])`, `rate(openshell_server_relay_expired_total[5m])`. Quote when it started.
2. `kubernetes_tabular_query` the supervisor pods (`os-supervisor-*`): phase, restarts. `fetch_pod_logs` one that restarts and quote the error.
3. `kubernetes_jq_query` the gateway Deployment: replicas, recent rollout (`metadata.generation`, conditions). A gateway that just restarted drops every session until supervisors reconnect.
4. Rejections with pending at capacity mean too many simultaneous relay opens on one replica: a capacity problem, not a crash.

## Write
Only when supervisor sessions are 0 for more than 10 minutes while supervisors are Running and the gateway shows no recent rollout, request once with `run_kubectl_command`: `rollout restart deployment/<gateway> -n <namespace>`. It interrupts every sandbox; say so. Never delete supervisor pods.

## Synthesize Findings
- **Summary**, **Diagnosis** (quoted metrics and pod state), **Impact** (which sandbox operations fail), **Root-cause fix** (capacity, network, gateway), **Could not verify**.
