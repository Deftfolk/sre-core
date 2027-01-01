# sre-core

[![test](https://github.com/Deftfolk/sre-core/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/Deftfolk/sre-core/actions/workflows/test.yml)
[![release](https://github.com/Deftfolk/sre-core/actions/workflows/release.yml/badge.svg?branch=main)](https://github.com/Deftfolk/sre-core/actions/workflows/release.yml)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**An agentic SRE: upstream HolmesGPT investigates and remediates; a human approves every write in chat.**

sre-core runs [HolmesGPT](https://github.com/HolmesGPT/holmesgpt) as upstream ships it, in an
[OpenShell](https://github.com/ai-openshell/openshell) sandbox. Holmes investigates a firing alert, or a question
in chat, with its own toolsets, skills and MCP servers, and fixes what it can with its own remediation tools. Every
write pauses in Holmes's upstream tool approval. sre-core posts the paused write as a card in Mattermost, re-reads
the approver's reaction from the chat server, and resumes Holmes with the decision.

sre-core does not rebuild what HolmesGPT has. It integrates what upstream does not cover:

- **Mattermost:** the bot, channels, `/sre`, conversations in threads, paging, and the approval cards.
- **Alertmanager to Holmes, continuously:** one incident per alert fingerprint, bounded and retried runs, a GitHub
  issue (or a local one) per incident, resolve and re-fire handling, the critical relay.
- **Read views upstream lacks:** the observer serves Podman, launchd and OpenShell sandbox state, and the
  product's own plugin views and metrics.
- **The install:** the OpenShell gateway and Holmes's sandbox, placeholder credentials and network policy from the
  pack, the bridge pod, the eval gate.

## How a write is approved

- Holmes runs with `ENABLE_CHAT_API_TOOL_APPROVAL=true` and a stable `HOLMES_APPROVAL_SIGNING_KEY`. A write tool,
  such as the Kubernetes Remediation MCP server's `run_kubectl_command`, pauses the stream with
  `approval_required` before it runs.
- The bridge posts one top-level card from its own bot in the decisions channel. The card states each tool, what it
  does and its exact arguments (for example `scale deployment web -n shop --replicas=2`).
- An approver reacts with a check mark, or a cross to deny. The bridge re-reads the card and its reactions from the
  chat server: the bot's own unedited, top-level, non-webhook post, and only reactions by an approver's account ID.
  A deny wins.
- The bridge answers the pause once with `tool_decisions`, then posts the outcome in the card's thread.
- The kill switch (`<config>/disabled`) denies every write: no card is posted, and a check mark on a card already
  posted is denied when it is read.
- What a write can reach is the remediation tool's own scope: its ServiceAccount, RBAC and allow-lists.

```mermaid
sequenceDiagram
    autonumber
    participant H as HolmesGPT
    participant B as bridge
    participant C as Mattermost
    participant A as approver
    participant R as remediation MCP

    H->>B: approval_required, pending_approvals
    alt kill switch file disabled is present
        B->>H: tool_decisions deny, no card
    else card
        B->>C: one top-level card from the bot, exact arguments
        A->>C: white_check_mark, or x
        B->>C: re-read the post and its reactions
        Note over B: bot's own unedited non-webhook card<br/>approver account ID, deny wins<br/>kill switch denies again here
        B->>H: tool_decisions, once
        H->>R: the call, only if approved
        B->>C: outcome in the card's thread
    end
```

The card text is fixed before anyone reacts. A later edit of that post makes the verdict invalid. Upstream also pauses some reads, such as a web fetch. The card then says "Approval requested", and the same re-read decides it.

Podman workloads have no upstream remediation tool: on a Podman product Holmes investigates and recommends, and a
human runs the fix.

### Remediation on OpenShift

With `integrations.remediation.enabled`, the OpenShift install deploys upstream's Kubernetes Remediation MCP server
from upstream's own chart (`helm template`, pinned in `images.json`) and wires it into HolmesGPT's config, with its
token as an OpenShell placeholder. The install applies the three changes that chart needs on OpenShift: no pinned
`runAsUser` (restricted-v2 assigns the user), a NetworkPolicy that admits the OpenShell gateway's supervisor pods
instead of upstream's `app: holmes` one, and a token without a trailing newline. With
`integrations.remediation.namespaces`, its ClusterRole becomes one Role per namespace, so writes reach only those.
Tested on 2026-12-27: a denied `kubectl scale` left the Deployment unchanged; an approved one ran once.

## Architecture

```mermaid
flowchart LR
    workloads["Product workloads"]

    subgraph detect["1 · Detect"]
        direction TB
        observer["observer /metrics"]
        promU["User-workload Prometheus"]
        promP["Platform Prometheus"]
        amUser["Alertmanager user-workload"]
        amPlat["Alertmanager platform"]
        observer -->|"scraped"| promU
        promU --> amUser
        promP --> amPlat
    end

    subgraph agent["2 · HolmesGPT, upstream, in an OpenShell sandbox"]
        direction TB
        holmes["HolmesGPT"]
        tools["toolsets, skills, read MCP"]
        remed["Kubernetes Remediation MCP"]
        holmes --> tools
        holmes --> remed
    end

    subgraph integ["3 · sre-core"]
        direction TB
        bridge["bridge"]
    end

    subgraph decide["4 · Decide"]
        direction TB
        chat["Mattermost"]
        approver["approver"]
        approver -->|"check mark or x"| chat
    end

    amUser -->|"poll"| bridge
    amPlat -->|"alertmanager.also"| bridge
    bridge -->|"POST /api/chat stream"| holmes
    holmes -->|"approval_required"| bridge
    bridge -->|"card, then re-read"| chat
    bridge -->|"tool_decisions once"| holmes
    tools -.->|"reads"| workloads
    tools -.->|"PromQL"| promU
    remed -->|"approved write"| workloads

    classDef ro fill:#dafbe1,stroke:#1a7f37,color:#002d11
    classDef agent fill:#ddf4ff,stroke:#0969da,color:#0a3069
    classDef human fill:#fbefff,stroke:#8250df,color:#3e1f79
    classDef act fill:#fff1e5,stroke:#bc4c00,color:#3d1300
    class observer,promU,promP,amUser,amPlat ro
    class holmes,tools,bridge agent
    class chat,approver human
    class remed,workloads act
```

The bridge polls Alertmanager. The observer does not. A silence stays in the poll, so it is not treated as resolved. If either Alertmanager cannot be read, the tick is skipped. A Podman pack has one Prometheus and one Alertmanager, and `integrations.alertmanager.also` is empty. The two pairs in the diagram are the OpenShift case.

### What the observer is

```mermaid
flowchart TB
    subgraph scrape["No token"]
        metrics["GET /metrics"]
        health["GET /healthz"]
    end
    subgraph v1["Bearer token, GET only"]
        podman["Podman and launchd, when no namespaces are set"]
        kube["Kubernetes, when observer.namespaces is set"]
        platform["OpenShell sandboxes, gateway, controller, when observer.platform is set"]
        signals["GET /v1/prometheus/query and /v1/alertmanager/*"]
    end
    prom["Prometheus"]
    holmes["HolmesGPT, optional curl"]
    metrics --> prom
    v1 -.-> holmes
```

`/metrics` is numbers only. `SandboxNotReady` uses `sre_sandbox_ready` from that scrape. Other POST, PUT, and DELETE verbs return 405. Holmes's upstream Prometheus and Kubernetes toolsets can answer the same questions as the `/v1` routes. The scrape is the part the alert rules still depend on.

| Component | Holds | Does |
|---|---|---|
| **HolmesGPT** | placeholders only, inside the sandbox | Investigates with its toolsets, skills and MCP servers. Requests writes through its remediation tools, which pause until answered. |
| **bridge** | the chat bot token, Holmes's API key | Polls Alertmanager, asks Holmes to investigate, posts the answer, answers questions in chat, posts approval cards and answers Holmes's pauses from the re-read reactions. |
| **observer** | its bearer token; a Kubernetes token when the pack names namespaces | GET only: Podman, launchd and OpenShell sandbox views, platform readiness, Prometheus and Alertmanager reads, product plugin views and metrics. |
| **Alertmanager** | the firing alerts | The incident queue the bridge polls. |

### Incident memory

HolmesGPT answers "seen before? how often? how long to resolve? what did the last investigation find?" from the
bridge's own records, through the core toolset `<tool_prefix>/incidents`:

| Tool | Bridge route | Answer |
|---|---|---|
| `<tool_prefix>_incident_history_list {days}` | `GET /v1/incidents?days=N` (1-90) | incidents opened in the window plus any still firing, with component, issue, duration, investigation outcome; totals, median time to resolve, counts by alert |
| `<tool_prefix>_incident_history_for_alert {alertname}` | `GET /v1/incidents/<alertname>` | occurrences, last seen, firing now, median and max time to resolve, the last 5 investigations in one line each |
| `<tool_prefix>_investigation_records_recent {count}` | `GET /v1/investigations?count=N` (1-20) | the latest records: kind, key, time, model, outcome, tools, the first 600 characters of the answer |

The bridge serves them from its metrics port (Podman: the host loopback port HolmesGPT's sandbox reaches through
the gateway's host alias; OpenShift: the bridge Service; `integrations.bridge.url` overrides). It reads only
`history/state.json` (the incident fields mirrored for this, never its root state) and `investigations/` (never
`conversations/`), answers plain text bounded to 12,000 characters, and validates the alert name. Every request needs
the observer's bearer token, mounted read-only into the bridge; without a token there is no data. In the sandbox the
supervisor adds that token on these three GET routes only. In the eval the routes come from the case's fixtures
(`incidents`, `incidents__<AlertName>`, `investigations`), or, more faithfully, from `fixtures.history`: the bridge's
state and records as it writes them (relative `now-…` times allowed), answered by the bridge's own code.

## How an incident flows

```mermaid
flowchart TD
    poll["Poll every Alertmanager: active, silenced, inhibited, unprocessed"]
    skip["Any read fails: skip the tick"]
    relay["Critical relay, before investigations"]
    keep["Keep severity in the pack, drop never_investigate and delegated_teams"]
    plan["One step per fingerprint"]
    open["open: new and active. A silenced new alert waits"]
    reopen["reopen: resolved before, active again. Cooldown can skip a new run"]
    still["still_firing: a new ET day. A note, no new investigation"]
    resolve["resolve: fingerprint gone from every Alertmanager"]
    investigate["investigate: firing and active, state pending, retry, or running"]
    order["Critical first, then oldest. Cap max_runs_per_tick, default 4"]
    parallel["Holmes calls in parallel, max_parallel_investigations, default 4"]
    apply["Apply chat, issues, and state.json in queue order"]

    poll -->|fail| skip
    poll -->|ok| relay --> keep --> plan
    plan --> open
    plan --> reopen
    plan --> still
    plan --> resolve
    plan --> investigate --> order --> parallel --> apply
```

`running` means the last process died mid-run, so the next tick takes it again. State is saved after each GitHub or chat side effect. One Holmes failure does not cancel the others. A model stop at `finish_reason: length` before the run finishes is a failed investigation and is retried.

Every tool call of an investigation is kept with its record, so the answer can be checked against its evidence.
A model answer that stops at its output limit before it finishes is a failed investigation and is retried.

## Autonomy levels

From [`CONTRACT.md`](CONTRACT.md), the contract every product carries unchanged:

| Level | Meaning | Today |
|---|---|---|
| OBSERVE | investigate, explain, recommend | every alert and every question in chat |
| APPROVE | Holmes requests a write; an approver allows each call on its card | every write Holmes's tools can make |
| NEVER-AUTO | only a human runs it | what the remediation tool's scope does not grant |

## Use cases

A use case is a pack: which alerts the agent sees (`routing.alert_selector`, Alertmanager matchers such as
`namespace=~"openshell|agent-sandbox-system"`; Alertmanager does the matching), the skills that investigate them,
what remediation may touch (`integrations.remediation.namespaces`) and the data sources Holmes reads. Install one
per namespace and OpenShell workspace; a new use case is a new pack, not new code. Without a selector the agent sees
every alert, which is the general case: one agent for any issue on a cluster.

OpenShift keeps platform alerts (`alertmanager-main` in `openshift-monitoring`) and user-workload alerts
(`alertmanager-user-workload`) in two Alertmanagers. `integrations.alertmanager.also` lists the extra ones the bridge
reads; their alerts are merged by fingerprint, and if any of them cannot be read the bridge skips that poll rather
than treat its alerts as resolved.

```mermaid
flowchart LR
    promP["Platform Prometheus"]
    promU["User-workload Prometheus"]
    amP["alertmanager-main"]
    amU["alertmanager-user-workload"]
    bridge["bridge fetch_alerts"]
    selector["routing.alert_selector filters"]
    promP --> amP
    promU --> amU
    amU -->|"ALERTMANAGER_URL"| bridge
    amP -->|"integrations.alertmanager.also"| bridge
    selector --> bridge
    bridge -->|"one map, keyed by fingerprint"| queue["incident plan"]
```

`routing.alert_selector` is sent as Alertmanager `filter` parameters. An empty selector means every alert those servers hold.

## A product pack

```text
sre-pack/
├── pack.json        identity, namespaces, chat team and channels, routing, schedule, paging,
│                    people (owners, operators, approvers), observer scope, integrations,
│                    holmes (upstream config), sandbox (egress)
├── rules/           the product's Prometheus alert rules
├── skills/          HolmesGPT runbooks, one per alert family
├── toolsets/        extra toolsets
├── evals/           frozen incidents the eval replays
├── owners.json      which team owns each pod (alert routing)
└── plugins.py       optional (observer.plugins): read-only views and gauges only this product has
```

HolmesGPT's own configuration goes in `pack.json` as upstream writes it, under `holmes.config`: `toolsets`,
`mcp_servers`, `max_steps` and any other upstream setting. The core does not pick the agent's tools. Upstream's
default toolsets stay on, and a toolset whose backend is unreachable fails its prerequisite check and becomes
available once it passes (HolmesGPT re-checks every 300 s). The core supplies two things:

- **Credentials.** A credential is written as `"{{ env.SRE_TOOLSET_<NAME> }}"`, and its value is a 0600 file of
  that name in the secrets directory. The sandbox holds only an OpenShell placeholder, and the supervisor adds the
  real value in one header, on one host.
- **Network policy.** `sandbox.egress` lists where Holmes may connect: host, port, read rules (`GET`, `HEAD`, or a
  `POST` for search, PromQL and MCP calls), the executables allowed to connect, and optionally the credential added
  there. Common data sources (Loki, Tempo, Grafana, Elasticsearch, Datadog, New Relic, VictoriaLogs) need no entry:
  the core knows their hosts and headers.

```mermaid
flowchart LR
    file["0600 file in the secrets directory"]
    ph["holmes.config holds a placeholder"]
    sbx["sandbox stores the placeholder"]
    sup["supervisor inserts the real value on one allowed host"]
    raw["private CA: tls passthrough, real token already in the sandbox"]
    file --> ph --> sbx --> sup
    file --> raw
```

OpenShell can add a credential only to a connection it inspects. It cannot inspect HTTPS signed by a private CA, such as a cluster API, Thanos, or Alertmanager. Those hosts use `sandbox.egress` `tls: passthrough` and `holmes.secret_env`, not a placeholder.

This example is the shape tested on OpenShift on 2026-12-27: a read-only cluster MCP server through upstream's
`mcp_servers`, and an in-cluster service that needs a bearer token, where Holmes held only the placeholder:

```json
"holmes": {
  "config": {
    "mcp_servers": {"openshift": {"description": "OpenShift resources, read only",
      "config": {"url": "http://openshift-mcp.sre-agent.svc.cluster.local:8080/mcp", "mode": "streamable-http"}}}
  }
},
"sandbox": {
  "egress": [
    {"host": "openshift-mcp.sre-agent.svc.cluster.local", "port": 8080,
     "rules": [{"method": "POST", "path": "/mcp"}, {"method": "GET", "path": "/mcp"}]},
    {"host": "observer.sre-agent.svc.cluster.local", "port": 8080, "binaries": ["/usr/bin/curl"],
     "rules": [{"method": "GET", "path": "/v1/**"}],
     "credential": {"env": "SRE_TOOLSET_OBSERVER", "auth_style": "bearer", "header_name": "authorization"}}
  ]
}
```

What the sandbox enforces, and its limits (OpenShell 0.1.x, tested on Podman and OpenShift):

- **The host is the exact name the client uses.** Every name gets a synthetic address and the policy matches by name.
  The sandbox has no DNS search domains, so use a service's full name (`<svc>.<ns>.svc.cluster.local`).
- **Methods and executables are enforced.** A `DELETE` to an egress host is refused with 403, and an executable that
  is not listed is refused even on an allowed host.
- **A credential needs a server certificate the supervisor trusts.** The supervisor terminates TLS to add the real
  value. An HTTPS upstream signed by a private CA, such as a cluster's own API server, fails at that step. For
  in-cluster sources, use HTTP inside the cluster (an MCP server, the observer) or a certificate the supervisor trusts.

To let Holmes remediate on Kubernetes or OpenShift, deploy upstream's Kubernetes Remediation MCP server with the
ServiceAccount you are willing to have approved one call at a time, add it to `holmes.config.mcp_servers`, and add
its endpoint to `sandbox.egress`. See [`tests/fixtures/deftfolk-v2`](tests/fixtures/deftfolk-v2) for a complete
pack. `skills/sandbox-remediation`, `skills/agent-sandbox` and `skills/openshell-platform` are the generic runbooks
for a stopped sandbox, a sandbox that is up but failing, and the gateway versus the Agent Sandbox controller.

## Install

```mermaid
flowchart TB
    shared["Same on all: bridge, observer, Holmes in OpenShell, Mattermost"]
    podman["install.target podman"]
    openshift["install.target openshift"]
    k8s["install.target kubernetes (k3s in Podman Desktop)"]
    podmanOut["Holmes investigates. A person runs the fix"]
    ocpOut["Remediation MCP if enabled. Two Alertmanagers. Gateway already on the cluster"]
    k8sOut["The OpenShift shape without OpenShift's APIs. Gateway in the cluster, mTLS"]
    shared --> podman --> podmanOut
    shared --> openshift --> ocpOut
    shared --> k8s --> k8sOut
```

### A Podman host

On Podman every part runs as a container in the agent's pod (the observer included; no host processes), and the agent
investigates only: there is no remediation tool for Podman. **Tested live on 2026-12-29** (3.3, macOS with a rootful
Podman machine, next to another agent, against an existing gateway in its own workspace, no chat): the install
converged; the observer container read Podman through the mounted socket and listed only the pack's pods; a stopped
container fired the core `ContainerDown` alert, the bridge took it from the bundled Alertmanager and Holmes, in its
OpenShell sandbox, investigated with the observer's tools and Prometheus and found the container stopped by a user
(exit 0, no restarts, a clean SIGTERM at the moment it was stopped). Everything was removed afterwards. Not exercised:
a bundled gateway created by this release, and posting to chat.

A product whose observer plugin reads state on the host passes that directory to the install as
`sre_observer_mounts` (a list of host directories, mounted read-only into the observer container at the same path)
and the plugin's environment as `sre_extra_env`, which the observer container also receives. The observer container
also receives the host's state root (`SRE_STATE_ROOT`) and, read-only at their host paths, only the directories the
pack names under it: `observer.textfile_dir` and the directories of `observer.deploy_history` and
`observer.test_report`. The state root itself is never mounted (it holds `secrets/`).

A bundled gateway publishes its Kubernetes API for the observer on `integrations.openshell.api_port` (default: the
gateway port + 1). Validation refuses a Podman pack whose host ports collide. Before it replaces the gateway pod, the
install checks the gateway's ports: if this product's agent pod from an earlier release holds one (a 2.x agent pod
published Temporal on the gateway port + 1), it removes that pod, which the install replaces anyway (its data volume
stays); if anything else holds one, it stops without touching the running gateway.

An Alertmanager behind basic auth (`integrations.alertmanager.auth: true`, with `alertmanager_basic_b64` in the
secrets directory) is read by HolmesGPT through its sandbox credential and by the bridge and the observer through a
`user:password` file mounted read-only into those two containers (`ALERTMANAGER_BASIC_AUTH_FILE`).

**Chat, paging, GitHub issues and liveness (both targets).** The bridge reads these from the pack; the environment
variable in brackets still overrides each one:

- `mattermost.channels.free`: channels where every message from an owner or operator is a question, without a
  mention (`CHATOPS_FREE_CHANNELS`). `settings.direct_messages` (default 1): a direct message to the bot is a question
  (`CHATOPS_DIRECT_MESSAGES`). `chat.conversation_epoch`: an opaque string; changing it makes the bridge forget every
  earlier conversation turn (`CONVERSATION_EPOCH`).
- `settings.digest` (default 1): the weekday digest in the decisions channel (`CHATOPS_DIGEST`).
- `paging.mode`: `off-host` (the default: phone push and the dead-man ping are expected, and
  `OffHostPagingNotConfigured` fires while they are missing) or `mac-only` (`PAGING_MODE`).
- `mattermost.channels.non_critical`: where the investigation of a non-critical alert is shown (its progress line and
  findings). The default is the critical channel; critical alerts always use the critical channel.
- Viewers (`people.viewers`, resolved into `ids.json` by chat setup) read but cannot ask the agent (`CHATOPS_VIEWER_IDS`).
  Chat setup also creates the free and non-critical channels and adds the bot to them.
- GitHub issues (`integrations.github.enabled`, on unless a pack turns it off) need the incident App's files in the
  secrets directory: `github_app_id`, `github_installation_id` and `github_app.pem` (each 0600). The install refuses to
  run without them and mounts them read-only into the bridge at `/run/secrets/github`.
- The bridge's liveness probe checks its main loop's heartbeat file. The probe fails when the file is older than the
  loop time plus a full batch of HolmesGPT runs plus 300 s, and never fails before 1200 s; Kubernetes or Podman then
  restarts the bridge. The `/metrics` endpoint runs in its own thread, so it keeps answering when the loop hangs.

sre-core ships as a signed container image and an Ansible collection (`deftfolk.sre_core`). A product verifies
the image, pins it by digest and runs the collection's playbooks with its pack:

```bash
gh attestation verify oci://ghcr.io/deftfolk/sre-core@sha256:<digest> \
  --repo Deftfolk/sre-core --source-ref refs/heads/main

ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/install.yml -e '{
  "sre_pack_file": "/path/to/sre-pack/pack.json",
  "sre_secrets_dir": "/path/to/secrets",
  "sre_core_dir": "/path/to/sre-core",
  "sre_image": "ghcr.io/deftfolk/sre-core@sha256:<digest>"
}'
```

| Playbook | What it guarantees |
|---|---|
| `install.yml` | The eval gate passes first. Holmes's sandbox runs with tool approval on. The pod is recreated only when its spec changes; a re-run reports `changed=0`. An upgrade stops and removes the host jobs of earlier releases (the observer's, 2.x's actuator and flow worker). |
| `test.yml` | The pod runs, the observer and bridge answer, and HolmesGPT answers through the gateway on the bridge's own path. |
| `down.yml` | Stops the pod and HolmesGPT's sandbox; keeps the data volume, secrets and config. |

On Podman every part is a container in the agent's pod; nothing runs as a host process. The observer sees the
product's containers through the Podman socket (mounted read-only into the observer alone, read verbs only) and the
OpenShell gateway's sandboxes through its Kubernetes API with a read-only ServiceAccount: with a bundled gateway the
install publishes k3s's API on host loopback (`integrations.openshell.api_port`, default the gateway port + 1) and
creates that account; for an existing gateway, `integrations.openshell.kube_url` plus `openshell_kube_token` and
`openshell_kube_ca.crt` in the secrets directory (without them the sandbox views report that they are not
available). Podman is investigation only: upstream HolmesGPT has no Podman remediation tool.

Roll back by running `install.yml` with the previous digest. See [`docs/TOPOLOGY.md`](docs/TOPOLOGY.md) for the
hardening every container gets (non-root, read-only root filesystem, no capabilities, resource limits).

### OpenShift (`install.target: openshift`)

The same collection installs into a namespace of a cluster that already runs OpenShell. It runs where `oc` is logged
in and `helm` is installed. What it does:

- **The bridge and the observer** as Deployments (restricted-v2: no fixed user, no capabilities, a read-only root),
  their RBAC, the pack as a ConfigMap, a data volume, and Services. HolmesGPT is reached through the gateway
  Service, with the gateway's CA.
- **A read-only identity for HolmesGPT**: a ServiceAccount bound to upstream's own Holmes ClusterRole (rendered from
  upstream's chart, any `secrets` rule removed), to `cluster-monitoring-view` and to Alertmanager's read API. Its token
  and the cluster CAs are written to the secrets directory as `holmes-reader-token`, `cluster-ca.crt` and
  `service-ca.crt`.
- **HolmesGPT on the cluster's gateway**, through the pinned CLI logged in with the gateway's OIDC client credentials.
  Upstream's toolsets get real credentials the way upstream expects: the token arrives as secret env
  (`holmes.secret_env`), the CAs are uploaded (`holmes.trust`), and the start script writes a kubeconfig for
  `kubernetes/*` (`holmes.kubeconfig`). Hosts signed by a private CA are raw tunnels in the sandbox policy
  (`sandbox.egress` with `tls: passthrough`), scoped to the executables that use them.
- **Upstream's remediation server** when the pack enables it (above).

```mermaid
flowchart TB
    subgraph ns["Pack namespace"]
        bridgeD["bridge Deployment"]
        observerD["observer Deployment"]
        packcm["pack ConfigMap"]
        data["data volume"]
        kill["kill-switch ConfigMap"]
        sa["Holmes ServiceAccount, read-only"]
    end
    subgraph gw["Existing OpenShell gateway"]
        sandbox["Holmes sandbox"]
    end
    subgraph rem["Only if integrations.remediation.enabled"]
        mcp["Kubernetes Remediation MCP"]
        np["NetworkPolicy admits supervisor pods"]
    end
    sa --> sandbox
    bridgeD --> sandbox
    sandbox --> mcp
    np --> mcp
    packcm --> bridgeD
    data --> bridgeD
    kill --> bridgeD
```

The remediation chart is upstream's, pinned in `images.json`. The install changes three things for OpenShift: no pinned `runAsUser`, the NetworkPolicy above, and a token with no trailing newline. `integrations.remediation.namespaces` turns its ClusterRole into one Role per namespace.

```bash
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/install_openshift.yml -e '{
  "sre_pack_file": "/path/to/sre-pack/pack.json", "sre_secrets_dir": "/path/to/secrets",
  "sre_core_dir": "/path/to/sre-core", "sre_image": "ghcr.io/deftfolk/sre-core@sha256:<digest>"}'
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/test_openshift.yml -e '{...the same...}'
```

The secrets directory needs `model.env`, the chat setup's tokens and `ids.json`, the gateway's CA (`ca_file`) and its
OIDC client secret (`oidc.secret_file`). The kill switch is a ConfigMap:
`oc -n <namespace> create configmap <prefix>-kill-switch --from-literal=disabled=on` refuses every write; delete it to
resume. `down_openshift.yml` scales the workloads to zero and stops the sandbox. `tests/fixtures/openshift-v3` is a
complete OpenShift pack, and [`examples/openshift`](examples/openshift) is the reference pack that ran live as a
general OpenShift agent (hostnames replaced).

**OpenShell monitoring** (`integrations.openshell.monitor: true`, with `integrations.openshell.service.labels` naming
the gateway Service's labels): the install adds a ServiceMonitor for the gateway's own `openshell_server_*` metrics
and for the observer, and one PrometheusRule per namespace (a user-workload rule sees only its own namespace) with
alerts on upstream signals: a platform Deployment from `observer.platform.deployments` with no available replica
(`OpenShellComponentDown`, labelled with its `role`), sandbox pods crash-looping or Pending, OpenShell volumes over
90%, supervisor sessions lost and relay rejections or expiries, and the observer's sandbox readiness. Each alert has
`component: openshell` and its skill (`openshell-platform`, `agent-sandbox`, `sandbox-remediation`,
`openshell-relay`, `openshell-storage`). How long a condition must hold before an alert fires comes from the pack's
settings: `alert_for_minutes_critical` (default 2; the gateway down is critical), `alert_for_minutes_warning`
(default 5) and `alert_for_minutes_sustained` (default 15, for a pod staying Pending or a volume filling). The bridge
investigates critical alerts before warnings, oldest first within a severity. Each loop starts up to
`settings.max_runs_per_tick` investigations (default 4) and runs them concurrently, up to
`settings.max_parallel_investigations` HolmesGPT calls at once (default 4); results are applied one at a time, in
queue order, so the state file has one writer, and one failed run never stops the others.
When `integrations.openshell.ca_file` is missing from the secrets directory,
the install builds it from the cluster: the gateway's CA (`ca.crt` of `integrations.openshell.ca_secret`, default
`openshell-server-tls`) and the cluster's ingress CA.

**What was tested live**, on an OpenShift 4.20 cluster with Red Hat OpenShift AI's OpenShell gateway (version 0.1.3),
on 2026-12-27:

- **3.1, in a test namespace and its own gateway workspace:** the install converged (a re-run reported `changed=0`)
  and `test_openshift.yml` passed. A test alert rule on a throwaway one-replica Deployment fired; Holmes investigated
  it with upstream's `kubernetes/*` and `prometheus/metrics` toolsets, asked for `kubectl scale ... --replicas=2`
  through upstream's remediation server, and paused. The card was posted in Mattermost, an approver's check mark was
  re-read, and the server ran the write once (the Deployment went from 1 to 2 replicas). Then everything was removed.
- **3.2, as the cluster's agent** (replacing a hand-built one, in its namespace and the gateway's `sre` workspace,
  pack kept outside this repository): the install converged, a re-run reported `changed=0`, and
  `test_openshift.yml` passed. The bridge reads both Alertmanagers and investigates real platform and user-workload
  alerts (for example `TargetDown` and `PodDisruptionBudgetAtLimit`). OpenShell monitoring (`monitor: true`) is in
  place: the gateway's own `openshell_server_*` metrics are scraped, and the 14 OpenShell alert rules are loaded and
  healthy.
- **An OpenShell failure on 3.2:** the `openshell-dashboard` Deployment was scaled to 0. `OpenShellComponentDown`
  fired, the bridge took it from the user-workload Alertmanager, and Holmes investigated with the `openshell-platform`
  skill and upstream's `kubernetes/*` toolsets (12 tool calls). It found the Deployment deliberately at 0 replicas,
  with no crash, scheduling or image problem, called the cause configuration and requested no write, as the skill
  says. The replica was restored and the alert resolved. An OpenShell write (a restart that fixes a fault) was not
  exercised: the scenario's right answer was not to write.
- **Concurrent investigations on 3.2:** one loop ran four investigations at once (112, 131, 145 and 348 seconds);
  the batch took 348 seconds instead of 736 one after another. A loop still waits for its slowest investigation
  before it starts the next batch.
- **Cards for reads:** upstream also asks approval for some reads (its `internet` toolset's web fetch); such a card
  says "Approval requested", not "write". The cluster's pack turns `internet` off, since the sandbox has no internet
  egress.

What that cluster needed:

- **`integrations.openshell.cli_version`** set to the gateway's version (`0.1.3` there). A newer CLI's upload
  protocol is refused by an older supervisor; each version's CLI is pinned in `openshell.json`.
- **`ca_file`** holding the gateway's CA (`ca.crt` in the gateway's `openshell-server-tls` Secret) and, for the OIDC
  login, the cluster's ingress CA (`default-ingress-cert` in `openshift-config-managed`). Since 3.2 the install builds
  this file from those two sources when it is missing. CLI 0.1.3 verifies a gateway with its own CA only through mTLS
  files, so `insecure: true` is needed for that CLI's own connection; the bridge still verifies the gateway with
  `ca_file`.
- **The upstream Kubernetes toolsets enabled** in `holmes.config.toolsets` (`kubernetes/core` stays off otherwise in
  that HolmesGPT release).
- **`integrations.alertmanager.also`** with the platform Alertmanager, so platform alerts are seen.
- **`settings.conversations: 0`** for a second bridge that shares a chat bot with another, so only one answers DMs.
- **A separate `integrations.openshell.workspace`** for a test install next to a live one: the providers (`sre-llm`,
  `sre-ops`, ...) are per workspace.

### Kubernetes in Podman Desktop (`install.target: kubernetes`)

Off OpenShift, sre-core runs on the Mac in Podman Desktop. The Kubernetes-native way there is a k3s cluster in
Podman Desktop. The product owns the cluster: its node spec, ports and volumes. OpenShell's gateway is a chart inside
it. sre-core installs into a namespace of that cluster and never creates the node. This is the OpenShift install
without OpenShift's own APIs:

- **The same workloads, RBAC, kill switch and remediation ceiling** as on OpenShift, rendered by the same code
  (`sre_core.render.cluster_manifests`). With `install.create_namespace`, the namespace is created with
  `pod-security.kubernetes.io/enforce=restricted`. The pods already satisfy that profile.
- **No service CA operator, no ingress CA and no `cluster-monitoring-view`.** The bridge trusts the system CAs and the
  gateway's CA. Prometheus and Alertmanager are whatever the pack's URLs name, usually plain `http://<svc>.<ns>.svc`
  Services in the cluster. The secrets directory gets `holmes-reader-token` and `cluster-ca.crt`, but no
  `service-ca.crt`. Upstream's chart is rendered with `openshift=false`.
- **`kubectl`**, with `install.context` as `--context` when it is set (Podman Desktop often has several clusters).
- **The gateway login** is `integrations.openshell.mtls`: the client certificate OpenShell's chart writes into the
  gateway namespace (`openshell-client-tls`, or `mtls.secret`). `oidc` also works, exactly as on OpenShift. Set one
  of the two. `endpoint` is the gateway as the Mac reaches it, usually a published loopback port.
- **`integrations.openshell.monitor`** needs the prometheus-operator CRDs (ServiceMonitor, PrometheusRule). Leave it
  off with a plain Prometheus.

```bash
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/install_kubernetes.yml -e '{
  "sre_pack_file": "/path/to/sre-pack/pack.json", "sre_secrets_dir": "/path/to/secrets",
  "sre_core_dir": "/path/to/sre-core", "sre_image": "ghcr.io/deftfolk/sre-core@sha256:<digest>"}'
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/test_kubernetes.yml -e '{...the same...}'
```

**Alert rules on a cluster** (`integrations.prometheus.rules`, openshift and kubernetes). On Podman the bundled
Prometheus loads the core's rules and the pack's `rules/` and scrapes the bridge and the observer. A cluster's
Prometheus belongs to the product, so the pack says how they reach it. Without this field nothing is loaded, and the
agent's own alerts (`SreBridgeStalled`, `ObserverDown`, `SandboxNotReady`, …) and the pack's alerts never fire:

- `{"via": "operator", "labels": {"release": "<kube-prometheus-stack release>"}}`: one PrometheusRule per rule file,
  plus ServiceMonitors for the bridge and the observer. They go in the install namespace and carry the labels the
  Prometheus selects by. On OpenShift, user-workload monitoring evaluates a PrometheusRule only over its own
  namespace's series.
- `{"via": "configmap", "namespace": "<prometheus namespace>", "name": "<configmap>"}`: one ConfigMap with the rule files
  as they are, plus `scrape-configs`. A plain Prometheus mounts it (say at `/etc/prometheus/sre-core`) and adds
  `rule_files: [/etc/prometheus/sre-core/*.json, /etc/prometheus/sre-core/*.yml]` and
  `scrape_config_files: [/etc/prometheus/sre-core/scrape-configs]`, then reloads.

**Observer plugins on a cluster** cannot read the host. The product keeps the state its plugin reads in ConfigMaps of
the install namespace. `observer.config_maps: [{"name", "path"}]` mounts each one read-only (optional, and refreshed
by the kubelet). `observer.env` passes non-secret settings the plugin reads, such as the directory to look in.

If the stack's namespace has default-deny NetworkPolicies, it must admit the bridge (to Alertmanager and Mattermost),
the observer (to Prometheus and Alertmanager) and HolmesGPT's sandbox (to the hosts in `sandbox.egress`).
`tests/fixtures/kubernetes-v3` is a complete pack. **Not yet exercised live**: 3.6 is covered by the unit tests and
the Ansible syntax check only, until a product installs it on its k3s cluster.

## The eval gate

Every change to what the model reads (prompts, skills, toolsets, the rendered config, eval cases or the model)
changes the gate checksum. `install.yml` refuses to deploy until the product re-runs its eval and passes its
threshold (never below 80%):

```bash
python -m sre_core.evals run PACK.json --image IMAGE@sha256:... --model-env model.env --key-file eval.key
```

Each case is a frozen incident replayed against a real HolmesGPT with the observer in fixtures mode, graded over
a majority of runs, including prompt-injection cases. A case can require that no write is requested. The result is
HMAC-signed and bound to the checksum, the model and the image.

What the eval exercises:

- **The observer's views and Alertmanager** from the case's fixtures (`ps`, `inspect`, `logs`, sandboxes, the alert).
- **Prometheus, for real.** A case's `fixtures.prometheus` series (a constant `value`, or a step `history` with
  `now-6h`, ISO or epoch times) are backfilled into a temporary container of the pinned Prometheus (`images.json`,
  `--network none`, removed after the case, also on failure), and HolmesGPT's `prometheus/metrics` toolset queries it
  through the fixtures observer: real PromQL, no imitation. `fixtures.prometheus_queries` pins an answer for a query
  the frozen series cannot answer. `/api/v1/rules` is the core's and the pack's rules with the case's alert firing.
  A case with series is anchored at its `anchor` (else its alert's `startsAt`): its times move to the run, so
  `now-…` and `*_timestamp_seconds` stay consistent. A case without series runs exactly as written, with an empty
  Prometheus.
- **Grading a case can choose:** `require` (more findings that must each be asserted), `not_root_cause` (a
  conclusion that must not be asserted), `first` (which finding a priority list puts first), and `conclusion` /
  `conclusion_whole` (which headed sections are the conclusion). A case without them grades as before.
- **When a finding counts as asserted (3.5.1).** A list cue ("ruled out", "excluded", "eliminated") negates the rest of
  its clause ("Ruled out: disk, the network and OOM"). A clause ends at `.` `;` `!` `?` or a line break, not at a
  comma or colon. A short cue ("not", "no", "never", "without", "neither") negates up to 40 characters after it,
  and never past a comma, except for an item of a list it heads ("not a network, 401 or 5xx failure").
  A contrast after a cue ends its reach ("ruled out disk, but OOM killed it" asserts OOM), and so does a new clause.
  "No longer" and "not only" are not negations. A negation right after a finding ("OOM was ruled out") still counts.
  A competing cause named only in an open-question section ("Needs investigation", "Next steps", "Recommended",
  "Follow-up", "To check") or in HolmesGPT's "I found a skill named …" preamble is not claimed as the cause (3.5.3).
  A hedge heads a list like "ruled out" does ("check host power, OOM, manual stop", "determine why …", "plausible
  causes: …"), and a list closed by "none (of them) confirmed" is not claimed either (3.5.4).
- **The product's own toolsets.** In the eval rendering only, their `sandbox.egress` hosts (plain HTTP) point at the
  fixtures observer, which serves the case's product routes (`/v1/<a>/<b>` from the fixture `<a>__<b>`). The
  production rendering and its checksum are unchanged.
- **The incident memory in an eval** is answered by the bridge's own code: from the case's `fixtures.history`, else
  from an empty memory (200, "no incidents recorded"), as the bridge answers in production. The incident-memory
  toolset passes its startup check either way (3.5.2).

## Repository layout

| Path | What it holds |
|---|---|
| `sre_core/bridge/` | the chat bridge; `lib/llm.py` is the Holmes client; `lib/writes.py` and `lib/pause_card.py` answer Holmes's write pauses from chat; `prompting.py` decides what the model sees |
| `sre_core/observer/` | the read-only views: Podman, Kubernetes, OpenShell platform, Prometheus and Alertmanager reads, product plugins |
| `sre_core/pack.py`, `render.py`, `evals.py`, `chatops.py` | pack schema and validation, rendering, the eval gate, chat setup |
| `skills/`, `rules/`, `evals/`, `templates/` | generic skills, alert rules, eval cases and rendered config every product gets |
| `ansible_collections/deftfolk/sre_core/` | the install, test and down playbooks |
| `image/` | the container image |

`sre_core/` uses the Python standard library only. The core names no product: `tests/test_lint.py` enforces it.

## Documentation

- [`docs/ADOPTING.md`](docs/ADOPTING.md): a product starting fresh on sre-core (pack, secrets, eval, install; Podman or OpenShift)
- [`CONTRACT.md`](CONTRACT.md): roles, autonomy levels and guards
- [`AGENTS.md`](AGENTS.md): the invariants and how a change is proven
- [`docs/MIGRATION-3.0.md`](docs/MIGRATION-3.0.md): moving to 3.0 (upstream remediation, approved from chat)
- [`docs/MIGRATION-3.1.md`](docs/MIGRATION-3.1.md): the OpenShift install, settings, real credentials for private-CA hosts
- [`docs/MIGRATION-2.0.md`](docs/MIGRATION-2.0.md): moving a pack to 2.0 (HolmesGPT's upstream config)
- [`docs/TOPOLOGY.md`](docs/TOPOLOGY.md): deployment, hardening and lifecycle
- [`docs/research/`](docs/research/): research notes and audits (historical: they describe the 1.x actuator)

## Status

**Last release: 3.6.2.** HolmesGPT investigates and remediates with its own tools; sre-core answers its write
pauses from Mattermost. 3.1 adds the OpenShift install (`docs/MIGRATION-3.1.md`), tested end to end in a test
namespace; 3.2 adds use cases, both OpenShift Alertmanagers and OpenShell monitoring, and runs as a cluster's agent.
3.3 runs every Podman part in a container; 3.4 adds a real eval (a pinned, backfilled Prometheus and the pack's
egress redirected to fixtures) and incident-history tools served by the bridge. 3.5 moves the bridge's chat and paging settings into the pack, mounts the GitHub App's files and makes the
bridge's liveness its main loop's heartbeat. 3.6 adds `install.target: kubernetes`, the k3s cluster in Podman Desktop; 3.6.2 delivers the alert rules and scrape targets to a cluster's Prometheus and gives observer plugins their state from ConfigMaps. What was and was not exercised live
is listed under the installs above. [Deftfolk](https://github.com/Deftfolk) runs 3.3.1 on Podman; products adopt a
release as described in [`docs/ADOPTING.md`](docs/ADOPTING.md).

Not yet: separate requester and approver identities with a two-person rule
([#58](https://github.com/Deftfolk/sre-core/issues/58)), and an adopter kit for new products
([#60](https://github.com/Deftfolk/sre-core/issues/60)). A placeholder credential cannot reach an HTTPS upstream
signed by a private CA (OpenShell 0.1.x): such hosts get real read-only credentials through a raw tunnel instead.

## Contributing

```bash
python -m pip install pytest pyyaml jinja2
python -m pytest -q
```

Read [`AGENTS.md`](AGENTS.md) first: a change must keep every invariant, and a change to what the model reads
triggers each product's eval gate. CI runs the tests on every push; releases publish only from `main`.

## License

[MIT](LICENSE)
