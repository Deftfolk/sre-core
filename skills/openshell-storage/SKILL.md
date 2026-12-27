---
name: openshell-storage
description: "OpenShell storage is failing: the gateway database has no available replica, or a volume in an OpenShell namespace is over 90% full (OpenShellComponentDown with role db, OpenShellVolumeFilling)."
---

# openshell-storage

## Goal
Find which volume or database is in trouble and what is filling it. Data is never deleted by the agent.

## Workflow
The alert names `namespace` and, for a volume, `persistentvolumeclaim`.
1. `execute_prometheus_range_query` `kubelet_volume_stats_used_bytes` and `kubelet_volume_stats_capacity_bytes` for that PVC over 24 hours: the growth rate and when it fills.
2. `kubernetes_jq_query` the PVC: storage class, requested size, whether `allowVolumeExpansion` is set on its class. Which pod mounts it (`kubernetes_jq_query` pods with that claim).
3. Database down: `kubernetes_tabular_query` its pods, `fetch_pod_logs` (previous too) and Events. A full disk, a failed mount or a crash on start each look different: quote the line.
4. A sandbox workspace PVC (`workspace-<workspace>--<name>`) filling belongs to that sandbox's owner.

## Write
None for data or volumes: deleting files, PVCs or pods with data, or resizing a volume, is for a human. A database Deployment with no available replica and no storage error may get one `run_kubectl_command`: `rollout restart deployment/<deployment> -n <namespace>`.

## Synthesize Findings
- **Summary**, **Diagnosis** (quoted usage and growth, pod state), **Impact**, **Root-cause fix** (expand the volume, clean up, retention), **Could not verify**.
