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

Podman workloads have no upstream remediation tool: on a Podman product Holmes investigates and recommends, and a
human runs the fix.

### Remediation on OpenShift (tested 2026-12-27)

Upstream's Kubernetes Remediation MCP server, rendered from upstream's Helm chart
(`mcpAddons.kubernetesRemediation.enabled=true`), with Holmes in the OpenShell sandbox. A denied
`kubectl scale` left the Deployment unchanged; an approved one ran once and the replicas changed. Holmes gets the
server exactly as upstream's chart renders its `mcp_servers` entry, with the token as a placeholder:

```json
"holmes": {"config": {"mcp_servers": {"kubernetes_remediation": {
  "description": "Kubernetes remediation & deep diagnostics - execute kubectl and run diagnostic pods",
  "approval_required_tools": ["run_kubectl_command"],
  "config": {"url": "http://<release>-k8s-remediation-mcp-server.<ns>.svc.cluster.local:8000/mcp",
             "mode": "streamable-http",
             "extra_headers": {"Authorization": "Bearer {{ env.SRE_TOOLSET_REMEDIATION }}"}}}}}},
"sandbox": {"egress": [{"host": "<release>-k8s-remediation-mcp-server.<ns>.svc.cluster.local", "port": 8000,
  "rules": [{"method": "POST", "path": "/mcp"}, {"method": "GET", "path": "/mcp"}],
  "credential": {"env": "SRE_TOOLSET_REMEDIATION", "auth_style": "bearer", "header_name": "authorization"}}]}
```

Three things the chart does not do for this setup:

- **OpenShift's `restricted-v2` refuses the server's pod**: the chart pins `runAsUser: 1000` and ignores
  `openshift: true`. Remove that field and let OpenShift assign the user.
- **Its NetworkPolicy admits only pods labelled `app: holmes`** in its own namespace. Holmes connects from the
  OpenShell supervisor in the gateway's namespace: disable the chart's policy and admit those pods instead.
- **The token Secret must hold the token without a trailing newline** (`--from-literal`, not a file from `echo`),
  or the server answers 401 to the right token.

The chart's ClusterRole lets the server patch, scale and delete workloads, exec into pods and patch nodes across the
cluster. A write still runs only after an approver's check mark on the card; narrow the role to the namespaces you
want Holmes to repair.

## Architecture

```mermaid
flowchart LR
    workloads[("<b>Product workloads</b><br/>Deployments, sandboxes")]

    subgraph detect["1 · Detect"]
        direction TB
        observer["<b>observer</b><br/>read-only views"]
        prom["<b>Prometheus</b>"]
        am["<b>Alertmanager</b>"]
        observer --> prom
    end

    subgraph agent["2 · Investigate and remediate (HolmesGPT, upstream)"]
        direction TB
        holmes["<b>HolmesGPT</b><br/>OpenShell sandbox"]
        tools["toolsets, skills,<br/>MCP servers"]
        remed["remediation tool<br/>(paused until approved)"]
        holmes --> tools
        holmes --> remed
    end

    subgraph integ["3 · Integrate (sre-core)"]
        direction TB
        bridge["<b>bridge</b><br/>alert loop, chat, approval cards"]
    end

    subgraph decide["4 · Decide (human)"]
        direction TB
        chat(["<b>Mattermost</b>"])
        approver(("approver"))
        approver -- "reaction on the card" --> chat
    end

    workloads -. "metrics, state" .-> observer
    am -- "firing alert, polled" --> bridge
    bridge -- "/api/chat (stream)" --> holmes
    holmes -- "approval_required" --> bridge
    bridge -- "card; re-read reactions" --> chat
    bridge -- "tool_decisions" --> holmes
    tools -. "reads" .-> workloads
    remed -- "the approved write" --> workloads
```

| Component | Holds | Does |
|---|---|---|
| **HolmesGPT** | placeholders only, inside the sandbox | Investigates with its toolsets, skills and MCP servers. Requests writes through its remediation tools, which pause until answered. |
| **bridge** | the chat bot token, Holmes's API key | Polls Alertmanager, asks Holmes to investigate, posts the answer, answers questions in chat, posts approval cards and answers Holmes's pauses from the re-read reactions. |
| **observer** | its bearer token; a Kubernetes token when the pack names namespaces | GET only: Podman, launchd and OpenShell sandbox views, platform readiness, Prometheus and Alertmanager reads, product plugin views and metrics. |
| **Alertmanager** | the firing alerts | The incident queue the bridge polls. |

## How an incident flows

```mermaid
sequenceDiagram
    autonumber
    participant AM as Alertmanager
    participant B as bridge
    participant H as HolmesGPT
    participant C as Mattermost
    participant A as approver

    AM->>B: firing alert (polled)
    B->>H: investigate (stream, tool approval on)
    Note over H: reads with its toolsets,<br/>skills and MCP servers
    H-->>B: approval_required (a write it wants to run)
    B->>C: one card from the bot, in the decisions channel
    A->>C: check mark, or x
    B->>C: re-read the card and its reactions
    Note over B: approver by account ID, deny wins,<br/>kill switch denies
    B->>H: tool_decisions (once)
    H-->>B: the write ran (or was refused), the answer
    B->>C: outcome in the card's thread
```

Every tool call of an investigation is kept with its record, so the answer can be checked against its evidence.
A model answer that stops at its output limit before it finishes is a failed investigation and is retried.

## Autonomy levels

From [`CONTRACT.md`](CONTRACT.md), the contract every product carries unchanged:

| Level | Meaning | Today |
|---|---|---|
| OBSERVE | investigate, explain, recommend | every alert and every question in chat |
| APPROVE | Holmes requests a write; an approver allows each call on its card | every write Holmes's tools can make |
| NEVER-AUTO | only a human runs it | what the remediation tool's scope does not grant |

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
| `install.yml` | The eval gate passes first. Holmes's sandbox runs with tool approval on. The pod is recreated only when its spec changes; a re-run reports `changed=0`. An upgrade from 2.x stops and removes the old actuator and flow-worker jobs. |
| `test.yml` | The pod runs, the observer and bridge answer, and HolmesGPT answers through the gateway on the bridge's own path. |
| `down.yml` | Stops the pod and the observer job; keeps the data volume, secrets and config. |

Roll back by running `install.yml` with the previous digest. See [`docs/TOPOLOGY.md`](docs/TOPOLOGY.md) for the
hardening every container gets (non-root, read-only root filesystem, no capabilities, resource limits).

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

- [`CONTRACT.md`](CONTRACT.md): roles, autonomy levels and guards
- [`AGENTS.md`](AGENTS.md): the invariants and how a change is proven
- [`docs/MIGRATION-3.0.md`](docs/MIGRATION-3.0.md): moving to 3.0 (upstream remediation, approved from chat)
- [`docs/MIGRATION-2.0.md`](docs/MIGRATION-2.0.md): moving a pack to 2.0 (HolmesGPT's upstream config)
- [`docs/TOPOLOGY.md`](docs/TOPOLOGY.md): deployment, hardening and lifecycle
- [`docs/research/`](docs/research/): research notes and audits (historical: they describe the 1.x actuator)

## Status

**Last release: 3.0.0.** HolmesGPT investigates and remediates with its own tools; sre-core answers its write
pauses from Mattermost. [Deftfolk](https://github.com/Deftfolk) runs 1.1.2 in production until it migrates.

Not yet: a deployment path for OpenShift in this repository (the install targets a Podman host with a bundled or
external OpenShell gateway), separate requester and approver identities with a two-person rule
([#58](https://github.com/Deftfolk/sre-core/issues/58)), and an adopter kit for new products
([#60](https://github.com/Deftfolk/sre-core/issues/60)). A placeholder credential cannot reach an HTTPS upstream
signed by a private CA (OpenShell 0.1.x), so the cluster is read through an in-cluster MCP server.

## Contributing

```bash
python -m pip install pytest pyyaml jinja2
python -m pytest -q
```

Read [`AGENTS.md`](AGENTS.md) first: a change must keep every invariant, and a change to what the model reads
triggers each product's eval gate. CI runs the tests on every push; releases publish only from `main`.

## License

[MIT](LICENSE)
