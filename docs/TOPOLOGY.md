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
