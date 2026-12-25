# sre-core

[![test](https://github.com/Deftfolk/sre-core/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/Deftfolk/sre-core/actions/workflows/test.yml)
[![release](https://github.com/Deftfolk/sre-core/actions/workflows/release.yml/badge.svg?branch=main)](https://github.com/Deftfolk/sre-core/actions/workflows/release.yml)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**An agentic SRE that investigates on its own and changes your system only with a human's signed approval.**

sre-core runs [HolmesGPT](https://github.com/robusta-dev/holmesgpt) in a locked-down sandbox to investigate every
alert, posts its findings to chat, and proposes a fix from a catalog you control. Nothing runs until an approver
reacts on a signed card, and then a separate, deterministic actuator runs it exactly once, through Ansible, and
checks that the alert cleared.

It is product-agnostic. A product becomes SRE-managed by writing a **pack**: its facts, its alert rules, its
skills and its action catalog. Everything else (the agent, the approval loop, the guards, the monitoring, the
eval gate, the deployment) comes from the core.

- **Investigates, never executes.** HolmesGPT gets read-only toolsets only, runs in an
  [OpenShell](https://github.com/ai-openshell/openshell) sandbox with deny-by-default egress, and holds no write
  credential, no container socket and no signing key.
- **Approval you can trust.** An action runs only after an approver's reaction, by account ID, on the bot's own
  unedited card whose text states the signed action. The approval is re-read from the chat server at execution
  time. A deny wins. Each approval runs at most once.
- **Your catalog is the ceiling.** The model can only propose actions and targets the product's catalog allows
  for the firing alert. Host configuration can narrow that, never widen it.
- **Guards on every action.** Rate limits, a loop breaker, Alertmanager confirmation, product gates, a kill switch
  and a postcondition check, enforced in code.
- **Durable.** Each proposal is a [Temporal](https://temporal.io) workflow: it survives restarts, and a request
  replayed after a crash never starts a second action.
- **Gated releases.** A change to anything the model reads must pass the product's eval before it can deploy.
  Every image is built on `main` and carries signed build provenance.

## Architecture

An alert moves left to right: detected by the agent's own monitoring, investigated read-only, decided by a human
in chat, and only then acted on by a separate, deterministic worker.

```mermaid
flowchart LR
    workloads[("<b>Product workloads</b><br/>containers, host jobs,<br/>sandboxes")]

    subgraph detect["1 · Detect"]
        direction TB
        observer["<b>observer</b><br/>read-only host view"]
        prom["<b>Prometheus</b>"]
        am["<b>Alertmanager</b>"]
        observer --> prom --> am
    end

    subgraph investigate["2 · Investigate (read-only)"]
        direction TB
        bridge["<b>bridge</b>"]
        holmes["<b>HolmesGPT</b><br/>in an OpenShell sandbox"]
        model(["model endpoint"])
        bridge -- "/api/chat" --> holmes --> model
    end

    subgraph decide["3 · Decide (human)"]
        direction TB
        chat(["<b>Mattermost</b><br/>summary, thread, signed card"])
        approver(("approver"))
        approver -- "✅ on the card" --> chat
    end

    subgraph act["4 · Act (governed)"]
        direction TB
        worker["<b>flow worker</b><br/>guards, ledger, at most once"]
        temporal["<b>Temporal</b>"]
        worker <--> temporal
    end

    workloads -. "metrics, state" .-> observer
    am -- "firing alert" --> bridge
    holmes -. "PromQL, logs, state" .-> detect
    bridge -- "findings" --> chat
    bridge -- "queued proposal" --> worker
    worker -- "card · approval re-read · outcome" --> chat
    worker -- "ansible-playbook<br/>--check, then apply" --> workloads

    classDef ro fill:#dafbe1,stroke:#1a7f37,color:#002d11
    classDef agent fill:#ddf4ff,stroke:#0969da,color:#0a3069
    classDef human fill:#fbefff,stroke:#8250df,color:#3e1f79
    classDef act fill:#fff1e5,stroke:#bc4c00,color:#3d1300
    class observer,prom,am ro
    class bridge,holmes agent
    class chat,approver human
    class model,workloads ext
    classDef ext fill:#f6f8fa,stroke:#57606a,color:#24292f
    class worker,temporal act
```

Each piece runs in one of three places. Two products on one host get two units that share nothing but the host
and the model endpoint.

```mermaid
flowchart TB
    subgraph host["Product host · one SRE unit per product"]
        direction LR
        subgraph pod["Pod: product-sre · own network and volume"]
            direction TB
            p1["bridge"]
            p2["Prometheus · Alertmanager<br/>(bundled, optional)"]
            p3["Temporal · PostgreSQL · UI"]
        end
        subgraph svc["Host services · launchd"]
            direction TB
            s1["observer<br/>127.0.0.1, bearer token"]
            s2["flow worker<br/>signing key, ledger"]
        end
        subgraph gw["OpenShell gateway"]
            direction TB
            g1["HolmesGPT sandbox<br/>workspace 'sre', deny-by-default egress"]
        end
    end
```

| Component | Runs as | Holds | Does |
|---|---|---|---|
| **bridge** | container in the pod | chat bot token, HolmesGPT API key | Polls Alertmanager, asks HolmesGPT to investigate, posts the summary and answers follow-ups in the thread, opens incident issues, validates and queues proposals. No signing key. |
| **HolmesGPT** | OpenShell sandbox | the model key, as a placeholder the gateway fills | Investigates with read-only toolsets: Prometheus, the observer, and the built-ins the pack enables. Proposes through `propose_<action>` frontend tools. |
| **observer** | launchd job on the host | its bearer token | Serves a redacted, read-only view of the product's containers, host jobs and sandboxes, plus metrics for Prometheus. No container mounts the Podman socket. |
| **flow worker** | launchd job on the host | the signing key, the actuator's chat token, the ledger | Runs one Temporal Action workflow per proposal: signs and posts the card, re-checks the approval and every guard, executes once, reports the outcome, checks the postcondition. |
| **Prometheus, Alertmanager** | containers in the pod | nothing secret | The agent's own monitoring, rendered from the core's and the pack's rules. Optional: a pack can point at existing ones. |
| **Temporal** | containers in the pod | its PostgreSQL data | Durable state for Action workflows. Ports on 127.0.0.1 only. |

Packs that don't enable `flow` run the earlier actuator instead: a launchd job every 60 seconds with the same
checks, signing and executors.

## How an incident flows

```mermaid
sequenceDiagram
    autonumber
    participant AM as Alertmanager
    participant B as bridge
    participant H as HolmesGPT (sandbox)
    participant C as Mattermost
    participant W as flow worker
    participant A as approver
    participant P as product

    AM->>B: firing alert (polled)
    B->>H: investigate (skill routed by alert)
    Note over H: read-only tool calls:<br/>metrics, logs, state
    H-->>B: findings + propose_restart_container(target)
    Note over B: target fits the alert in the catalog,<br/>grounded in a tool result,<br/>one per investigation
    B->>C: incident summary (points to the card)
    W->>B: take queued proposal
    Note over W: kill switch, catalog ceiling,<br/>loop breaker, rate limits
    W->>C: signed action card
    A->>C: ✅ on the card
    W->>C: re-read the approval from the chat server
    W->>AM: alert still firing?
    Note over W: every guard again, product gates,<br/>ledger records "started"
    W->>P: ansible-playbook --check, then apply
    W->>C: outcome in the card's thread
    W->>AM: after the window: alert resolved?
    alt still firing
        W->>C: page the approvers
    end
```

The model can stop at any step: it can explain without proposing, or propose nothing at all. It can never run
anything, and a proposal it makes is only a request until a human approves it.

## Autonomy levels

From [`CONTRACT.md`](CONTRACT.md), the contract every product carries unchanged:

| Level | Meaning | Today |
|---|---|---|
| OBSERVE | investigate, explain, recommend | ✅ every alert and every question in chat |
| AUTO-READ | automatic, read-only actions | not in catalogs yet |
| AUTO-NOTIFY | act without approval, post the outcome, undo on ❌ | not allowed yet: needs the R1 guards ([#22](https://github.com/Deftfolk/sre-core/issues/22)) |
| APPROVE | a human approves each execution on a signed card | ✅ the only level a catalog may use (`guards.CEILING_LEVELS`) |
| NEVER-AUTO | only a human runs it | ✅ anything outside the catalog: data, restores, secrets, schema changes |

## A product pack

```text
sre-pack/
├── pack.json        identity, namespaces, chat team and channels, routing, schedule, paging,
│                    people (owners, operators, approvers), observer scope,
│                    integrations (Prometheus, Alertmanager, OpenShell, flow)
├── catalog.json     actions, their targets, the alerts that may trigger each, and the level
├── playbooks/       one Ansible playbook per action
├── rules/           the product's Prometheus alert rules
├── skills/          HolmesGPT runbooks, one per alert family
├── toolsets/        extra read-only toolsets
├── evals/           frozen incidents the eval replays
├── owners.json      which team owns each pod (alert routing)
└── plugins.py       optional: executors, gates and observer views only this product has
```

A catalog entry, from the reference pack:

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

The core turns each action into a `propose_restart_container` tool whose `target` is an enum of the targets the
firing alert allows. See [`tests/fixtures/deftfolk-v2`](tests/fixtures/deftfolk-v2) for a complete pack.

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
| `sre_core/bridge/` | the chat bridge; `prompting.py` decides what the model sees |
| `sre_core/flow/` | the Temporal Action workflow and worker (the only code that imports `temporalio`) |
| `sre_core/observer/` | the read-only host view |
| `sre_core/actuator.py`, `runner.py`, `guards.py`, `cards.py`, `executors.py` | approval check, signing, guards, ledger, executors |
| `sre_core/pack.py`, `render.py`, `evals.py` | pack schema and validation, rendering, the eval gate |
| `skills/`, `rules/`, `evals/`, `templates/` | generic skills, alert rules, eval cases and rendered config every product gets |
| `ansible_collections/deftfolk/sre_core/` | the install, test and down playbooks |
| `image/` | the container image |

`sre_core/` uses the Python standard library only, apart from `sre_core/flow/`. The core names no product:
`tests/test_lint.py` enforces it.

## Documentation

- [`CONTRACT.md`](CONTRACT.md): roles, autonomy levels and guards
- [`AGENTS.md`](AGENTS.md): the invariants and how a change is proven
- [`docs/TOPOLOGY.md`](docs/TOPOLOGY.md): deployment, hardening and lifecycle
- [`docs/REMEDIATION-ROADMAP.md`](docs/REMEDIATION-ROADMAP.md): what comes next (R0–R5)
- [`docs/BUILD-VS-ADOPT.md`](docs/BUILD-VS-ADOPT.md): why HolmesGPT, Ansible and Temporal
- [`docs/research/`](docs/research/): research notes and audits

## Status

**1.1.2.** In production for [Deftfolk](https://github.com/Deftfolk), its reference product, at the APPROVE
level, proven end to end: alert, sandboxed investigation, signed card, approval, one Ansible action, postcondition.

Not yet: separate requester and approver identities with a two-person rule
([#58](https://github.com/Deftfolk/sre-core/issues/58)), an adopter kit for new products
([#60](https://github.com/Deftfolk/sre-core/issues/60)), automatic actions (AUTO-NOTIFY), and actions beyond
restarts. See the [roadmap](https://github.com/Deftfolk/sre-core/issues/41).

## Contributing

```bash
python -m pip install pytest pyyaml jinja2
python -m pytest -q
```

Read [`AGENTS.md`](AGENTS.md) first: a change must keep every invariant, and a change to what the model reads
triggers each product's eval gate. CI runs the tests on every push; releases publish only from `main`.

## License

[MIT](LICENSE)
