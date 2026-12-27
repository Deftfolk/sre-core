# sre-core

[![test](https://github.com/Deftfolk/sre-core/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/Deftfolk/sre-core/actions/workflows/test.yml)
[![release](https://github.com/Deftfolk/sre-core/actions/workflows/release.yml/badge.svg?branch=main)](https://github.com/Deftfolk/sre-core/actions/workflows/release.yml)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**An agentic SRE that investigates on its own and changes a system only after a human approves a signed card.**

sre-core runs [HolmesGPT](https://github.com/robusta-dev/holmesgpt) as the only model. Holmes investigates a firing
alert, or a question in chat, with read-only tools. When a skill says a catalogued action would fix it, Holmes
calls `propose_<action>` once. That call only queues a file. A separate actuator signs the card, posts it with
its own bot, re-reads the reaction from the chat server, and runs the catalogued action once.

## Flagship use case

Operate agents that run in [OpenShell](https://github.com/ai-openshell/openshell), and operate OpenShell
itself. Holmes lives in one sandbox. The workload it repairs is another sandbox, or the gateway and the
Agent Sandbox controller that keep those sandboxes alive.

A sandbox is stopped. Its Sandbox object is `Suspended`, so the Agent Sandbox controller has created no
pod. The gateway Deployment and the controller Deployment are healthy. Prometheus sees the sandbox metric
at 0. Alertmanager fires. The bridge polls that alert and asks Holmes to investigate.

Holmes reads the Sandbox (`agents.x-k8s.io/v1beta1`), the gateway Deployment, and the controller
Deployment. It does not apply a Sandbox. A partial apply of `spec.operatingMode` changes the gateway
generation, and the replacement pod never receives its bootstrap secret. When the skill's checks pass,
Holmes calls `propose_resume_sandbox` once.

The actuator posts a signed card. A check mark from an approver is re-read from the chat server. A deny
wins and nothing runs. After the alert has been firing for `confirm_minutes`, the actuator runs
`openshell sandbox start`. The gateway creates the supervisor and the bootstrap secret. The controller
then creates the pod. Start is only for a gateway phase of Stopped, Completed, or Error. A Ready sandbox
is not restarted that way.

When the gateway Deployment or the controller Deployment is the thing that is down, Holmes proposes a
rollout of that Deployment instead of a sandbox start. A gateway rollout interrupts every sandbox,
including Holmes. A policy denial is read, not written. A node is read, not cordoned.

The same card, the same re-read, and the same guards apply to every other catalogued action. Ansible and
a named Deployment rollout are executors a pack can add. They are not this use case.

It is product-agnostic. A product becomes SRE-managed by writing a **pack**: its facts, its alert rules, its
skills and its action catalog. The core ships the agent loop, the approval check, the guards, the observer,
and the executors. Secrets stay in the product's secrets directory. They never go in the core or in a pack.

- **Investigates, never executes.** Holmes runs as upstream ships it, with all its toolsets, in an
  [OpenShell](https://github.com/ai-openshell/openshell) sandbox with deny-by-default egress. What it can reach
  is read-only: the sandbox allows read methods only, per host and per binary, and holds no write credential,
  no container socket and no signing key. Only the bash toolset is always off. A cluster MCP server, when a product adds one,
  is for those reads. It is not how an action runs.
- **Approval you can trust.** An action runs only after an approver's reaction, by account ID, on the
  actuator bot's own unedited, top-level, non-webhook card whose text states the signed action. The actuator
  re-reads that reaction from the chat server. A chat message, including one from Temporal, is never the
  approval. A deny wins. Each approval runs at most once.
- **Your catalog is the ceiling.** The model can only propose actions and targets the product's catalog
  allows for the firing alert. Host configuration can narrow that, never widen it. The only level a catalog
  may use is APPROVE.
- **Guards on every action.** A kill switch, the catalog ceiling, rate limits (3 in 24 hours, and the same
  action on the same target at most once in 6 hours), a loop breaker, Alertmanager confirmation, product
  gates and a postcondition check. The alert must still be firing, under the same name and fingerprint, for
  `confirm_minutes` (default 5). An approval before that is refused, not delayed. The ledger records
  `started` before the executor runs.
- **The ledger has to outlive the pod.** `audit.jsonl` and the open-card state are the memory of what
  already started. Point the actuator's `--state` directory at durable storage. An empty directory forgets
  the rate limits and can run an action again after a restart.
- **Gated releases.** A change to anything the model reads must pass the product's eval before it can deploy.
  Every image is built on `main` and carries signed build provenance.

## Architecture

An alert moves left to right: Alertmanager is the incident queue, Holmes investigates read-only, a human
decides on a signed card, and the actuator runs one catalogued executor.

```mermaid
flowchart LR
    workloads[("<b>Product workloads</b><br/>Deployments, sandboxes")]

    subgraph detect["1 · Detect"]
        direction TB
        observer["<b>observer</b><br/>read-only"]
        prom["<b>Prometheus</b>"]
        am["<b>Alertmanager</b>"]
        observer --> prom
        am
    end

    subgraph investigate["2 · Investigate (read-only)"]
        direction TB
        bridge["<b>bridge</b>"]
        holmes["<b>HolmesGPT</b><br/>OpenShell sandbox"]
        model(["model endpoint"])
        bridge -- "/api/chat" --> holmes --> model
    end

    subgraph decide["3 · Decide (human)"]
        direction TB
        chat(["<b>chat server</b><br/>Mattermost API"])
        approver(("approver"))
        approver -- "reaction on the card" --> chat
    end

    subgraph act["4 · Act (governed)"]
        direction TB
        actuator["<b>actuator</b><br/>guards, ledger, one run"]
    end

    workloads -. "metrics, state" .-> observer
    prom -. "numbers" .-> observer
    am -- "firing alert, polled" --> bridge
    holmes -. "PromQL, alerts, cluster reads" .-> observer
    bridge -- "queued proposal" --> actuator
    actuator -- "card, re-read, outcome" --> chat
    actuator -- "catalog executor" --> workloads

    classDef ro fill:#dafbe1,stroke:#1a7f37,color:#002d11
    classDef agent fill:#ddf4ff,stroke:#0969da,color:#0a3069
    classDef human fill:#fbefff,stroke:#8250df,color:#3e1f79
    classDef act fill:#fff1e5,stroke:#bc4c00,color:#3d1300
    classDef ext fill:#f6f8fa,stroke:#57606a,color:#24292f
    class observer,prom,am ro
    class bridge,holmes agent
    class chat,approver human
    class model,workloads ext
    class actuator act
```

Prometheus evaluates rules and stores metrics. Alertmanager is the queue the bridge polls: fingerprint,
`startsAt`, silence, inhibition. A PromQL tool does not replace it. A pack may use the platform's
Prometheus and Alertmanager. The bundled Podman stack remains available for the single-host install.

Holmes is the only model. The bridge is an HTTP client of Holmes (`sre_core/bridge/lib/llm.py` despite the
name) plus the chat and proposal queue. The actuator is not a second model. `sre_core/flow/` is an optional
Temporal workflow for packs that set `flow.enabled`; it does not replace the approval re-read.

| Component | Holds | Does |
|---|---|---|
| **bridge** | chat bot token, Holmes URL | Polls Alertmanager, asks Holmes to investigate, posts the summary, answers questions in the configured channels, queues `propose_*` calls. No signing key. |
| **HolmesGPT** | the model key, inside the sandbox | Read-only investigation. Skills route the alert. Cluster reads come from the observer and, when the product configures one, an MCP server. Proposes through `propose_<action>`. |
| **observer** | its bearer token; a Kubernetes token when the pack names namespaces | GET only. Podman or Kubernetes views, sandbox readiness, platform readiness, `GET /v1/prometheus/query`, `GET /v1/alertmanager/alerts`, `GET /v1/alertmanager/silences`, policy denials. |
| **actuator** | the signing key, its own chat token, the ledger, the executor credentials | One cycle: take a queued proposal, sign and post the card, re-read the reaction, run the guards, record `started`, execute once, post the outcome, check the postcondition. |
| **Alertmanager** | the firing alerts | The incident queue. The bridge polls it. The actuator reads it again before executing. |
| **Temporal** (`sre_core/flow/`) | its own database, when a pack enables it | Optional durable wait. Nothing outside `sre_core/flow/` imports `temporalio`. A workflow message is not an approval. |

## How an incident flows

This is the flagship flow: a stopped sandbox, then one gateway start. Any other catalogued action uses the
same card and the same guards, and a different executor.

```mermaid
sequenceDiagram
    autonumber
    participant AM as Alertmanager
    participant B as bridge
    participant H as HolmesGPT
    participant C as chat server
    participant W as actuator
    participant A as approver
    participant G as OpenShell gateway

    AM->>B: SandboxSuspended (polled)
    B->>H: investigate (sandbox-remediation)
    Note over H: read the Sandbox, gateway,<br/>and controller. No writes.
    H-->>B: propose_resume_sandbox once
    Note over B: catalog ceiling, one proposal
    W->>B: take the queued proposal
    W->>C: signed card from the actuator bot
    A->>C: check mark, or x
    W->>C: re-read the reaction from the chat server
    Note over W: deny wins
    W->>AM: still firing for confirm_minutes, same fingerprint
    Note over W: kill switch, catalog, breaker, rate limits<br/>ledger records started
    W->>G: sandbox start, once
    W->>C: outcome in the card's thread
    W->>AM: after the window, did the alert resolve?
    alt still firing
        W->>C: page the approvers
    end
```

Holmes can explain and propose nothing. A proposal is a request until the actuator re-reads an approval.
An `x` from an approver refuses the action. A model answer that stops at its output limit (`finish_reason:
length` or `max_tokens`) before any proposal is a failed investigation and is retried, not stored as done.

## What an approved action can run

The catalog `kind` selects the executor.

| Kind | What it does |
|---|---|
| `openshell_start` | The flagship action. Start one stopped sandbox through the OpenShell gateway CLI. |
| `kubernetes_rollout` | Roll one named Deployment, such as the gateway or the Agent Sandbox controller. The namespace is the catalog target's `namespace`, otherwise `KUBE_ROLLOUT_NAMESPACE`. |
| `ansible_playbook` | The pack's playbook for that action. `--check` first, then apply. |
| `holmes_resume` | Does not run. The chat client resumes Holmes after it re-reads the reaction. |

`openshell_start` is the sandbox start. The Agent Sandbox controller creates the workload pod from the
Sandbox object. The gateway creates the supervisor, the bootstrap secret, the network policy and the
scheduling gate. Applying `spec.operatingMode` does neither. `sandbox start` runs only when the gateway
phase is Stopped, Completed, or Error. A Ready sandbox is not restarted by start. Stop runs only when the
phase is Ready.

OpenShell 0.1.x cannot change a sandbox's main process. If that command is `sleep`, a new pod does not
start Holmes. `templates/openshell/holmes-ensure.sh` checks health inside the sandbox and starts the
server. If the listen port stays held after the server dies, it stops and starts that sandbox once, then
starts the server again, at most once per 30 minutes.

The gateway client-credentials token has no refresh token. `gateway login` then opens a browser and waits.
`templates/openshell/sandbox-lifecycle.sh` uses the client secret instead, and only re-registers after a
command the cached token cannot run.

A gateway rollout restarts the gateway process and interrupts every sandbox on it, including Holmes. The
catalog can name that action. It is not a routine restart.

## Autonomy levels

From [`CONTRACT.md`](CONTRACT.md), the contract every product carries unchanged:

| Level | Meaning | Today |
|---|---|---|
| OBSERVE | investigate, explain, recommend | every alert and every question in chat |
| AUTO-READ | automatic, read-only actions | not in catalogs yet |
| AUTO-NOTIFY | act without approval, post the outcome, undo on a deny | not allowed yet: needs the R1 guards ([#22](https://github.com/Deftfolk/sre-core/issues/22)) |
| APPROVE | a human approves each execution on a signed card | the only level a catalog may use (`guards.CEILING_LEVELS`) |
| NEVER-AUTO | only a human runs it | anything outside the catalog: data, restores, secrets, schema changes, node cordon, policy edits, silences |

## A product pack

```text
sre-pack/
├── pack.json        identity, namespaces, chat team and channels, routing, schedule, paging,
│                    people (owners, operators, approvers), observer scope,
│                    integrations (Prometheus, Alertmanager, OpenShell, flow)
├── catalog.json     actions, their targets, the alerts that may trigger each, and the level
├── playbooks/       one Ansible playbook per ansible_playbook action
├── rules/           the product's Prometheus alert rules
├── skills/          HolmesGPT runbooks, one per alert family
├── toolsets/        extra read-only toolsets
├── evals/           frozen incidents the eval replays
├── owners.json      which team owns each pod (alert routing)
└── plugins.py       optional: executors, gates and observer views only this product has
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

The flagship catalog entry names the sandbox and the alert that may start it:

```json
"resume_sandbox": {
  "kind": "openshell_start",
  "summary": "start one stopped sandbox through the gateway",
  "targets": {
    "demo": {
      "level": "APPROVE",
      "alerts": { "SandboxSuspended": {} }
    }
  }
}
```

Another entry, from the reference pack, is the same shape with a different kind:

```json
"restart_container": {
  "kind": "ansible_playbook",
  "summary": "restart one container of pod deftfolk (volumes and data untouched)",
  "targets": {
    "searxng": {
      "level": "APPROVE",
      "container": "deftfolk-searxng",
      "alerts": { "SearxngDown": {}, "ContainerRestarting": { "container": "deftfolk-searxng" } }
    }
  }
}
```

The core turns each action into a `propose_<action>` tool whose `target` is an enum of the targets the
firing alert allows. See [`tests/fixtures/deftfolk-v2`](tests/fixtures/deftfolk-v2) for a complete pack.
`skills/sandbox-remediation`, `skills/agent-sandbox` and `skills/openshell-platform` are the generic
runbooks for a stopped sandbox, a sandbox that is up but failing, and the gateway versus the Agent
Sandbox controller.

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
| `install.yml` | The eval gate passes first. The pod is recreated only when its spec changes; a re-run reports `changed=0`. |
| `test.yml` | The pod runs, the observer and bridge answer, the flow worker runs and Temporal answers, and HolmesGPT answers through the gateway on the bridge's own path. |
| `down.yml` | Stops the pod and host jobs; keeps the data volume, secrets and config. |

Roll back by running `install.yml` with the previous digest. See [`docs/TOPOLOGY.md`](docs/TOPOLOGY.md) for the
hardening every container gets (non-root, read-only root filesystem, no capabilities, resource limits).

On Kubernetes the bridge, observer and actuator are separate deployments. They share a data volume. The
actuator `--state` directory is on that volume, not an emptyDir. Holmes runs in OpenShell. The product's
Prometheus and Alertmanager stay the platform's. A cluster MCP server is a separate deployment the sandbox
policy allows Holmes to call; this image does not contain it.

## The eval gate

Every change to what the model reads (prompts, skills, toolsets, rendered rules, eval cases, the catalog or the
model) changes the gate checksum. `install.yml` refuses to deploy until the product re-runs its eval and passes
its threshold (never below 80%):

```bash
python -m sre_core.evals run PACK.json --image IMAGE@sha256:... --model-env model.env --key-file eval.key
```

Each case is a frozen incident replayed against a real HolmesGPT with the observer in fixtures mode, graded over
a majority of runs, including prompt-injection cases. The result is HMAC-signed and bound to the checksum, the
model and the image.

## Repository layout

| Path | What it holds |
|---|---|
| `sre_core/bridge/` | the chat bridge; `llm.py` is the Holmes HTTP client; `prompting.py` decides what the model sees |
| `sre_core/flow/` | the optional Temporal Action workflow (the only code that imports `temporalio`) |
| `sre_core/observer/` | the read-only view: Podman, Kubernetes, platform metrics, Prometheus and Alertmanager reads |
| `sre_core/actuator.py`, `runner.py`, `guards.py`, `cards.py`, `executors.py`, `proposals.py` | approval check, signing, guards, ledger, executors, the proposal queue |
| `sre_core/pack.py`, `render.py`, `evals.py` | pack schema and validation, rendering, the eval gate |
| `skills/`, `rules/`, `evals/`, `templates/` | generic skills, alert rules, eval cases and rendered config every product gets |
| `templates/openshell/` | gateway lifecycle and the Holmes ensure script |
| `ansible_collections/deftfolk/sre_core/` | the install, test and down playbooks |
| `image/` | the container image |

`sre_core/` uses the Python standard library only, apart from `sre_core/flow/`. The core names no product:
`tests/test_lint.py` enforces it.

## Documentation

- [`CONTRACT.md`](CONTRACT.md): roles, autonomy levels and guards
- [`AGENTS.md`](AGENTS.md): the invariants and how a change is proven
- [`docs/TOPOLOGY.md`](docs/TOPOLOGY.md): deployment, hardening and lifecycle
- [`docs/MIGRATION-2.0.md`](docs/MIGRATION-2.0.md): moving a pack to 2.0 (HolmesGPT's upstream config)
- [`docs/REMEDIATION-ROADMAP.md`](docs/REMEDIATION-ROADMAP.md): what comes next (R0–R5)
- [`docs/BUILD-VS-ADOPT.md`](docs/BUILD-VS-ADOPT.md): why HolmesGPT, Ansible and Temporal
- [`docs/research/`](docs/research/): research notes and audits

## Status

**Last release: 2.0.0** (HolmesGPT as upstream ships it; `docs/MIGRATION-2.0.md`). [Deftfolk](https://github.com/Deftfolk) runs 1.1.2 in production at the APPROVE level until it migrates.

The flagship path on current `main` has been run end to end: a stopped OpenShell sandbox, a read-only
investigation, a signed card, the approval re-read, one gateway start, and the sandbox Ready again. A deny
on a card stops the action and does not change the target. The same actuator can roll the gateway or the
Agent Sandbox controller when that Deployment is the fault. Holmes is brought back by `holmes-ensure.sh`
when the sandbox command cannot.

Not yet: separate requester and approver identities with a two-person rule
([#58](https://github.com/Deftfolk/sre-core/issues/58)), an adopter kit for new products
([#60](https://github.com/Deftfolk/sre-core/issues/60)), automatic actions (AUTO-NOTIFY), and a released
image that contains this tree. A cluster MCP server is not part of this repository; if its image cannot be
pulled, it can run only on a node that already has it. See the
[roadmap](https://github.com/Deftfolk/sre-core/issues/41).

## Contributing

```bash
python -m pip install pytest pyyaml jinja2
python -m pytest -q
```

Read [`AGENTS.md`](AGENTS.md) first: a change must keep every invariant, and a change to what the model reads
triggers each product's eval gate. CI runs the tests on every push; releases publish only from `main`.

## License

[MIT](LICENSE)
