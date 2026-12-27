# Deployment topology

One topology for every product. Each product that uses sre-core gets its own SRE agent unit on its Podman host;
two products on one host are two units side by side that share nothing but the host and the model endpoint.

```
                       product host (Podman)
 ┌──────────────────────────────────────────────────────────────────────────────┐
 │  pod <product>-sre            network <product>-sre    volume <product>-sre-data │
 │   ├─ bridge         alerts → HolmesGPT → chat; answers write pauses from chat     │
 │   ├─ prometheus     agent's monitoring                (only when bundled)        │
 │   └─ alertmanager                                     (only when bundled)        │
 │                                                                                  │
 │  host service  observer   127.0.0.1:<port>, bearer token, read-only podman view  │
 │  OpenShell     HolmesGPT  its sandbox (upstream, tool approval on), placeholders  │
 └──────────────────────────────────────────────────────────────────────────────┘
        │ chat (the product's own Mattermost)      │ model endpoint (shared)
```

| Unit | How it runs | Holds |
|---|---|---|
| pod `<product>-sre` | `podman kube play`, restart Always, its own network | bridge: chat bot token, HolmesGPT API key. Never the model key. |
| observer | host service (launchd), KeepAlive | its bearer token; reads only the product's pods (pack `observer.pods`) |
| HolmesGPT | an OpenShell sandbox in the gateway's `sre` workspace | placeholders only; the model key and data-source credentials stay with the gateway's providers; its approval signing key |

## Rules

- **Images by digest only.** The core image is built and attested by sre-core's release workflow from main; a
  product verifies the attestation before pinning the digest. Third-party images (Prometheus, Alertmanager) are
  pinned by multi-arch digest in `images.json`.
- **Ports on 127.0.0.1 only.** Nothing listens on another interface.
- **Every container** runs non-root with a read-only root filesystem, all capabilities dropped, memory and CPU
  limits and a liveness probe.
- **Secrets** are 0600 files in the product's secrets directory, outside any repository. The pod receives them as
  Secret documents piped to `podman kube play`; they are never written into the config directory.
- **Config** is rendered from the pack (no secrets) and mounted read-only.
- **Data**: the volume `<product>-sre-data` (incident history, Prometheus and Alertmanager data) is created once
  and never removed by any role; back it up with the product's backups.
- **HolmesGPT in a sandbox** (always, since 1.0) runs on the product's OpenShell gateway with a deny-by-default
  policy rendered from the pack, and with upstream tool approval on: every write waits for an approver's reaction
  on the bridge's card. The pod holds no HolmesGPT container.

## Lifecycle (one Ansible collection: deftfolk.sre_core)

| Step | Playbook | Guarantee |
|---|---|---|
| install / upgrade | `install` | the eval gate passes first; the pod is recreated only when its spec checksum changes; a re-run reports `changed=0` |
| stop | `down` | pod and host services stopped; volume, secrets and config kept |
| verify | `test` | pod running, observer and bridge answer, HolmesGPT answers through the gateway |
| roll back | `install` with the previous image digest | the same path as an upgrade |

## OpenShift (`install.target: openshift`, since 3.1)

| Where | What | Identity |
|---|---|---|
| `<install.namespace>` | the bridge (Deployment, Recreate, data PVC) and the observer (Deployment, Service) | their own ServiceAccounts: the bridge reads Alertmanager; the observer reads pods, logs, events, deployments and sandboxes, and Thanos |
| the gateway's namespace | HolmesGPT in the OpenShell sandbox (upstream image, uploaded config) | `<prefix>-holmes-reader`: upstream's Holmes ClusterRole without `secrets`, `cluster-monitoring-view`, Alertmanager read |
| `integrations.remediation.namespace` | upstream's Kubernetes Remediation MCP server, when enabled | upstream's ClusterRole, or one Role per `integrations.remediation.namespaces` |

Every Deployment is restricted-v2: no fixed user, `runAsNonRoot`, seccomp `RuntimeDefault`, no capabilities, a
read-only root, requests and a memory limit (`install.resources`). The bridge trusts the gateway's CA and the
cluster's service CA (an init container builds its bundle) and reaches HolmesGPT through the gateway Service. The
remediation server admits only the gateway's supervisor pods (NetworkPolicy) and checks a bearer token HolmesGPT holds
as an OpenShell placeholder. The kill switch is the ConfigMap `<prefix>-kill-switch`.
