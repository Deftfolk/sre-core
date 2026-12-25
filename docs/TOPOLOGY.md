# Deployment topology

One topology for every product. Each product that uses sre-core gets its own SRE agent unit on its Podman host;
two products on one host are two units side by side that share nothing but the host and the model endpoint.

```
                       product host (Podman)
 ┌──────────────────────────────────────────────────────────────────────────────┐
 │  pod <product>-sre            network <product>-sre    volume <product>-sre-data │
 │   ├─ bridge         alerts → HolmesGPT → chat; queues proposals (no signing key) │
 │   ├─ holmes         HolmesGPT, read-only tools        (absent when sandboxed)    │
 │   ├─ prometheus     agent's monitoring                (only when bundled)        │
 │   └─ alertmanager                                     (only when bundled)        │
 │                                                                                  │
 │  host service  observer   127.0.0.1:<port>, bearer token, read-only podman view  │
 │  host service  actuator   every 60 s: signs, posts cards, executes approved once │
 └──────────────────────────────────────────────────────────────────────────────┘
        │ chat (the product's own Mattermost)      │ model endpoint (shared)
```

| Unit | How it runs | Holds |
|---|---|---|
| pod `<product>-sre` | `podman kube play`, restart Always, its own network | bridge: chat bot token, HolmesGPT API key. holmes: the model key. Never the actuator's keys. |
| observer | host service (launchd), KeepAlive | its bearer token; reads only the product's pods (pack `observer.pods`) |
| actuator | host service, every 60 s | the signing key, its own chat bot token, the ledger and audit log; nothing of it is mounted into a container |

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
- **HolmesGPT in a sandbox** (pack `holmes.placement: sandbox`) runs on the product's existing OpenShell gateway
  with a deny-by-default policy rendered from the pack; the pod then holds no HolmesGPT container.

## Lifecycle (one Ansible collection: deftfolk.sre_core)

| Step | Playbook | Guarantee |
|---|---|---|
| install / upgrade | `install` | the eval gate passes first; the pod is recreated only when its spec checksum changes; a re-run reports `changed=0` |
| stop | `down` | pod and host services stopped; volume, secrets and config kept |
| verify | `test` | pod running, observer and bridge answer, actuator's last run exited 0 |
| roll back | `install` with the previous image digest | the same path as an upgrade |
