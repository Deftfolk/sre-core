# Plan: from library to runnable SRE agent product

> **Historical (superseded by sre-core 3.0).** This document plans the 1.x/2.x actuator, catalog and Temporal
> design, which 3.0 removed: remediation is HolmesGPT's own upstream tools, approved from chat (`docs/MIGRATION-3.0.md`).

Today sre-core is a library (`pack`, `cards`, `actuator` engine). Everything needed to *run* an SRE agent — the
bridge, observer, HolmesGPT config, skills, evals, sandbox policies, alert rules, image, install automation,
chat setup — still lives in the products (Altoguarda's deploy repo, Deftfolk's `deploy/sre`). This plan moves
the generic part of each into sre-core, so a product installs the agent by writing a pack and pinning sre-core.

Each task is one reviewable change with its own acceptance test. Tasks are grouped into five releases (A–E).
No product switches to a task's output until that task's test passes; products switch one component at a time.

## Target layout

```
sre_core/
  pack.py               sre-pack v1 (as today) and v2
  cards.py              records, signatures, catalog, validators
  actuator/             engine, guards, executors, plugin registry, CLI
  bridge/               alert intake, investigations, conversations, slash command, incident records,
                        critical relay, proposals (HolmesGPT frontend tools), telemetry
  observer/             read-only host view: podman, launchd, OpenShell, deploy history; redaction; fixtures
  render.py             (pack, secrets dir) -> rendered config files; the eval gate checksum
  evals/                runner, grader, signed result
  lint.py               rules, Alertmanager config, alert <-> skill <-> metric
  chatops.py            bots, channels, webhook, slash command, account-ID resolution
templates/              HolmesGPT config, toolsets, model list, prompts; OpenShell policy and profiles;
                        Prometheus, Alertmanager, blackbox; pod and host-service (launchd) units
skills/  rules/  evals/cases/     generic runbooks, self-health/sandbox/probe/host-job rules, generic cases
ansible_collections/deftfolk/sre_core/   roles and playbooks: install, upgrade, down, uninstall, test, actions
image/Containerfile     the bridge, observer, actuator and tools on the pinned HolmesGPT base
examples/minimal-pack/  a generic product used by CI and the install guide
docs/PACK.md  docs/INSTALL.md  CONTRACT.md
```

A product supplies only: `sre-pack/` (pack.json, catalog.json, plugins, its skills, rules, eval cases, toolsets,
playbooks, owners map) and a secrets directory (0600 files with names the core fixes). It pins one image digest
and the collection's sha256, and verifies the image's build provenance.

## Release A — engine (pack v2, guards, executors)

| # | Task | Acceptance test |
|---|---|---|
| A1 | Pack v2 schema: install (pod, volume, networks), integrations (Prometheus/Alertmanager bundled or external, observer, bridge ports, chat, GitHub optional, OpenShell), holmes (placement pod/sandbox, model, toolsets), routing (skill table, owners), observer (redaction, collectors), budgets, chat (bots, webhook, slash, proposal prop), people, actions (catalog, signer, plugins), eval, sandbox extras, metric and job-label prefixes. v1 keeps loading unchanged. | v1 packs load to the same mapping; the Deftfolk pack loads as v2; every invalid key is reported at once |
| A2 | Guard engine and record schema 1.1 (`level`, `trigger`): per-target and daily rate limits, loop breaker, Alertmanager confirmation for non-human triggers, postcondition, levels capped at APPROVE until the contract's guards for a higher level exist. Catalog loaded from `catalog.json`. | Deftfolk's guard cases pass; a 0.1.0 record without `level`/`trigger` signs byte-identically (live cards keep verifying) |
| A3 | Executors and plugins: `ansible_playbook` (check mode, run, rescue), `container_exec_json`, `rollback_pins`; explicit plugin registration from the pack directory only; actuator-only signing; `python -m sre_core.actuator`. | fake-io tests; a plugin outside the pack directory is refused; dry-run never executes |

## Release B — what HolmesGPT sees and says

| # | Task | Acceptance test |
|---|---|---|
| B1 | Observer: merged implementation (structure, redaction, deploy history; fixtures mode; actuator and sandbox metrics), every product fact from the pack. | product golden responses replay identically; Deftfolk fixture cases pass |
| B2 | Renderer and templates: HolmesGPT config, toolsets, model list, prompts, monitoring files, OpenShell policy and profiles. | a Deftfolk-equivalent pack renders byte-identical files to Deftfolk's current renderer |
| B3 | Bridge move: intake, investigation loop, budgets, conversations, slash command, incident records (GitHub optional), critical relay, health slots, telemetry; routing by the alert's `skill` annotation, then the pack table. No behaviour change. | product prompt/routing/card goldens pass against the core; generic bridge and chat tests ported |
| B4 | Proposals through HolmesGPT frontend tools and webhook intake, behind `actions.signer` / `alertmanager.intake`. | Deftfolk's bridge tests; with the old signer the goldens are unchanged |

## Release C — proof the agent is good

| # | Task | Acceptance test |
|---|---|---|
| C1 | Evals: runner without promptfoo (reuses observer fixtures), grader with competing causes, negation and proposal assertions, HMAC-signed result bound to the config checksum, image and model; one case schema with a converter. | the grader reproduces both products' recorded verdicts from stored answers; a tampered result exits 3 |
| C2 | Lint: rules, Alertmanager config, blackbox, alert <-> skill <-> metric (offline mode); purity check (no product name, port or path in the core). | green on `examples/minimal-pack` |
| C3 | Generic skills (sandbox, container crash loop, host job, model endpoint, self-health, disk pressure, target down, probe failing), rules with promtool tests, generic eval cases. | promtool tests; lint; purity |

## Release D — install it

| # | Task | Acceptance test |
|---|---|---|
| D1 | Chat setup: `sre` and `sre-actuator` bots (actuator identity separate), channels from the pack, webhook, slash command, tokens to secret files, account-ID resolution. | a fake chat server records the calls; a second run makes no writes |
| D2 | Ansible collection roles: inputs, secrets, render, eval gate, observer, actuator, pod, sandbox (on an existing OpenShell gateway), chat, down, uninstall (keeps the data volume), test. | lint, syntax check, template goldens; re-run `changed=0` |
| D3 | Core action playbooks: restart container, restart pod, restart host job, converge — driven by catalog targets. | `--check` on a fake inventory; an uncatalogued target is refused |

## Release E — ship it

| # | Task | Acceptance test |
|---|---|---|
| E1 | Image and release workflow on GitHub-hosted runners: build, push to GHCR, build-provenance attestation, collection tarball and its sha256 inside the image and in the release. | `gh attestation verify --repo Deftfolk/sre-core` passes; image tree hash matches the commit |
| E2 | End-to-end proof on a clean Mac with `examples/minimal-pack`: bundled monitoring, HolmesGPT in the pod, a sample service as the product. | install, re-run `changed=0`, test green; kill the service → investigation → proposal card → approval → restart → outcome posted; uninstall keeps the volume |

## Products adopting it

Each product moves one component at a time, in this order: pin + provenance (nothing used) → pack v2 → lint →
evals → observer (shadow run, diff, switch) → rendered HolmesGPT config and sandbox policy → bridge → chat setup →
actuator for non-trading/low-risk actions (dry-run beside the old engine, then switch) → actuator-only signing →
high-risk product actions last, after a dry-run period and the owner's approval. Each step: deploy `--check`,
re-run `changed=0`, the product's goldens and eval gate.

## Release F — Deftfolk maintains it

| # | Task | Acceptance test |
|---|---|---|
| F1 | `AGENTS.md` for coding agents: the boundary (no product facts in the core), the invariants in README, how to change the contract (major version), the test and eval gates | an agent-authored PR that adds a product name fails the purity check |
| F2 | Protected `main` (ruleset: pull request, required checks, no force-push or deletion), `CODEOWNERS` | direct push refused |
| F3 | Required checks: unit tests, lint, purity, template goldens, the eval harness on stored answers; a contract-conformance suite each product also runs on its own pack | a red check blocks merge |
| F4 | Automated releases from `main` (image + attestation + collection sha256) and dependency updates (Renovate) pinned by digest | a merged change yields an attested image; a pin PR opens in each product |
| F5 | Deftfolk's agents work sre-core issues through the same flow as Deftfolk itself; products report defects as issues here | an issue → agent PR → review → release → product pin PR, end to end |

Once F is done, a new sre-core release reaches a product only as a pin PR that the product's own tests, eval gate and
`changed=0` check must pass; each product keeps its own pack, actions and approvals.

## Decisions (made 2026-12-24, by the owner's delegation)

1. **One image** built on the pinned HolmesGPT digest both products already use.
2. **The Ansible collection ships inside that attested image** and is extracted by digest (no separate fetch).
3. **v1 targets macOS** (launchd, Podman), the platform both products run on; Linux (systemd) later behind the same roles.
4. **OpenShell:** the core sandboxes HolmesGPT on a product's existing gateway; it does not run a gateway in v1.
5. **Releases are published from `main`.**
6. **No live renames:** alert names, metric prefix and card prop stay per product, set in its pack.
