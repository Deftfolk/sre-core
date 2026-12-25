> Independent adversarial audit, 2026-12-25 (main @ 3bfe1ce). Findings were spot-checked before acting; fixed items: H4 (babccc0), H6 (1597037), security 1-3/5/7a (1c5b3c6). One claim was wrong: AGENTS.md does record the temporalio exception.

## sre-core adversarial review (main @ 3bfe1ce, 1.1.0; `pytest`: 199 passed, 1 skipped)

I did not edit or run anything beyond tests and reads. **[V]** means I checked it in code. **[O]** means opinion or inference.

### 1. Components and accidental complexity

**H1. A new product gets four runtimes and two orchestrators.** Each product gets:
- a Podman pod: bridge, Prometheus, Alertmanager, and with flow on also temporal-db, temporal-setup, temporal and the UI;
- its own privileged k3s pod (`<pod>-openshell`), running the Agent Sandbox controller, the OpenShell chart and the sandbox;
- launchd jobs for the observer and for the actuator or flow worker.

The doc puts this at about 1.5 GB of RAM for k3s alone. "Products never share a gateway" (BUILD-VS-ADOPT §7.10), so two products on one host means two k3s clusters. The bridge reaches HolmesGPT through hostAliases → gvproxy → host loopback → gateway → sandbox (pod.yaml.j2:22-26). [V]
- **Recommendation:** pick one substrate per deployment. On a host, either everything in k3s (bridge, monitoring and Temporal as k8s workloads next to the gateway) or no k3s. Today's mix pays for both.

**H2. Temporal adds four containers and buys little.** [V]
- `flow/worker.py` still polls the bridge queue through `podman exec` every 30 s (worker.py:51-61, runner.py:442-452).
- `Action` polls chat every 30 s (action.py:29).
- The `wake` Update has no caller anywhere in the repo.
- Autonomy is APPROVE-only (`CEILING_LEVELS={"APPROVE"}`, guards.py:29).

So Temporal replaces a 60 s launchd loop with a 30 s workflow loop, plus Postgres. Both paths are maintained, and `down`/`test` don't know about flow (see H6).
- **Recommendation:** freeze `flow` behind a flag. Delete one path before 2.0. Only adopt Temporal once there are real long waits (AUTO-NOTIFY undo windows, the R1 graduation work) and an event-driven intake.

**H3. There are still two signers.** `actions.signer: bridge` is still accepted (pack.py:410). The bridge path mounts `ACTIONS_HMAC_KEY` into the pod (pod.yaml.j2) and has no `trigger`, so Alertmanager confirmation never applies to it (roadmap D9, still open). [V]
- **Recommendation:** remove the bridge signer. It is a major-version change, so make it 2.0.

**M1. The actuator↔bridge IPC is `podman exec … --flag` plus "parse the last JSON line"** (actuator.py:132, runner.py:444). This is the single biggest blocker to Kubernetes and to HA. [V]
- **Recommendation:** use a small authenticated HTTP endpoint on the bridge, or a queue.

**M2. Hand-rolled code where existing tools fit.** [V]/[O]
- The pack validator is about 490 lines of imperative checks (pack.py) with no published JSON Schema. Products can't validate in an IDE or CI without importing the core. Publish `sre-pack/v2` as JSON Schema and validate with it.
- The observer re-implements Podman/launchd/OpenShell views. That is justified on Podman (no socket in the investigator), but on Kubernetes it should be HolmesGPT's read-only kubernetes toolset with RBAC.

**M3. The eval runs HolmesGPT in a plain Podman container, not the sandbox** (decision 10, eval_runner.py:199). The gate never exercises the egress policy or placeholder credentials, so a toolset blocked in production can pass the eval. [V]/[O]
- **Recommendation:** run the eval in the `sre` workspace with fixtures.

**On Mattermost:** the core does not ship or bundle Mattermost. Chat is product-supplied, and `integrations.chat.kind` must be `mattermost` (pack.py:~326). [V] [O] Don't add a Mattermost container per product. It is a heavy stateful service with its own upgrades and backups. Keep chat external and build the chat-adapter interface (roadmap R4.1) so Slack or Teams can satisfy the same approval checks.

### 2. Product-agnostic and adoptable today?

**H4. Code defect: the observer and the actuator don't use the `sre` workspace.** Install scopes every CLI call with `OPENSHELL_WORKSPACE=sre` (openshell_sandbox.yml `sre_osh_ws`). But:
- `observer/openshell.py:29-40` runs the CLI with no workspace;
- `observer.plist.j2` and `actuator.plist.j2` don't set it;
- the bundled wrapper only sets the gateway (openshell.yml, wrapper task);
- `pack.SRE_WORKSPACE` is defined (pack.py:180) and used nowhere.

[V] for all of the above. [O] Unless the CLI keeps a sticky current workspace (unverified), `/v1/sandboxes`, the sandbox metrics, the SandboxNotReady alerts and `restart_workload` on sandboxed targets look at the default workspace and miss HolmesGPT.
- **Recommendation:** export `OPENSHELL_WORKSPACE` in the wrapper and the plists, and add a test.

**H5. Hidden macOS/Podman assumptions.** [V]
- `launchctl`, `~/Library/LaunchAgents` and `/opt/homebrew/bin` are hard-coded (install main.yml, plists).
- `host_gateway_ip` defaults to the gvproxy address `192.168.127.254` (openshell.json).
- Everything binds 127.0.0.1, and sandboxes and the bridge reach host services through gvproxy. [O] On Linux, rootful or rootless Podman, a 127.0.0.1-bound host port is not reachable that way, so the observer and the gateway path break.
- `sre_python: /usr/bin/python3` is 3.9.6 here, but the project requires 3.11 or newer (pyproject).

**M4. A new product has no guide or example to follow.** PLAN's `examples/minimal-pack`, `docs/PACK.md` and `docs/INSTALL.md` don't exist, and neither does the E2 end-to-end proof. [V] What a new product must hand-author:
- the pack v2 (about 15 sections), `catalog.json` and plugins (arbitrary Python loaded next to the signing key, with no hash check: R2.8 is open);
- skills, rules, eval cases, toolsets, the model list, an owners file and playbooks;
- `model.env` and the chat setup (`ids.json`, tokens);
- extracting `sre_core_dir` from the image itself, which no role does;
- running the eval, then install.

The only reference is the Deftfolk fixture.

**M5. Schema rough edges.** [V]
- `alertmanager.intake: webhook` is accepted, but no receiver exists. The bridge only polls `/api/v2/alerts` (incident.py:76).
- `openshell.mode: off` passes the enum check, then a second check refuses it (pack.py, openshell block vs the placement check).
- The error for a sandboxed target without a CLI, "needs integrations.openshell.cli" (executors.py:145-146), contradicts bundled mode, which forbids `cli`. runner.py:480 fills it in, so this is mostly a misleading message.

**M6. The version and compatibility story is thin.** [V]
- Images are tagged only by git SHA (release.yml). There is no semver tag, GitHub release or changelog, although pyproject says 1.1.0 and the contract says "a contract change is a major version".
- 1.0 hard-refuses old packs with no deprecation window.
- **Recommendation:** tag releases by semver, publish notes listing pack or contract breaks, and support N-1 pack schemas.

### 3. Kubernetes/OpenShift

- **Helps:** config by `sandbox upload`, workspaces mapping to namespaces, everything pinned by digest, and Ansible as the single install path.
- **Hurts, and needs a rewrite:** [V]/[O]
  - the install role (all `podman`/`launchctl` shell);
  - the observer (Podman/launchd);
  - the executors (`podman exec`, `podman pod restart`, actuator.py:347-379);
  - the actuator↔bridge IPC;
  - the single-writer JSON-file state;
  - Temporal colocated in the agent pod.
- [O] I estimate 50-60% of the operational code changes.
- **Recommendation:** make Kubernetes the primary model now. Treat k3s-in-Podman as just "a cluster", and turn the bridge, actuator, observer and Temporal into Deployments with a Helm chart.

### 4. Operability

**H6. The lifecycle roles are incomplete.** [V]
- `down` unloads only the observer and actuator. It leaves `sre-flow-worker` running, and that job holds the signing key. It also never stops the OpenShell pod or the sandbox (down/tasks/main.yml:8-20).
- `test` hard-codes `sre-actuator`, so it fails whenever flow is on. It never checks the gateway or the HolmesGPT sandbox (test/tasks/main.yml:28-33).
- There is no uninstall role, although PLAN D2 lists one.

**H7. HolmesGPT can hang after a sandbox restart (risk, not tested).** The config and the `.uploaded` marker are uploaded only when the sandbox is recreated (`when: sre_osh_sandbox_run.changed`). `holmes-start.sh` loops forever until the marker exists. The sandbox runs with `--restart-policy always`. [V] [O] If `/sandbox` doesn't survive a pod restart or a host reboot, HolmesGPT hangs until someone re-runs install, while the sandbox phase may still show Ready.
- **Recommendation:** verify against OpenShell. Either upload on every converge, or have the start script fail after a timeout so it restart-loops visibly.

**M7. State and HA.** [V]
- The ledger, `open.json`, `guards.json` and `queue_seen` are JSON files rewritten whole; `audit.jsonl` is re-read on every check.
- There is one actuator and no HA.
- With flow on, at-most-once relies on Temporal (workflow-ID dedup, `maximum_attempts=1`). `run_approved` doesn't consult a ledger by proposal ID (runner.py:326-350).

**M8. Open defects the roadmap marked R0.** [V]
- D6: `action_counters` has no caller (actuator.py:404), so the outcome metric isn't exported.
- D7: `reset_breaker` has no caller or CLI (guards.py:112).
- D8: in dry-run, `run_approved` returns before the executor (runner.py:336-339), so `ansible --check` never runs.
- D1, D3, D4 and D5 are fixed: the kill switch (runner.py:167, 332), the `.taken` queue (proposals.py:205-235), postcondition pages, and a positive proposal eval case.
- The bridge is about 2,750 lines with 7 tests.

**Failure modes:**
- *Gateway or model down:* the bridge can't investigate, and nothing falls back to deterministic paging (only the SandboxNotReady and OpenShellUnreachable rules).
- *Mattermost down:* nothing can be approved. That is acceptable (fail closed), but the critical relay runs through the same server.
- *Temporal down:* proposals sit in the bridge queue until it returns.

[O] None of these is covered by an end-to-end test.

### 5. Docs vs code

| Doc claim | What the code does |
|---|---|
| README status says 0.1.0; module table lists 4 modules; "Next:" lists work already shipped | pyproject is 1.1.0; there are many more modules |
| TOPOLOGY.md draws a `holmes` container in the pod and says "the product's existing OpenShell gateway" | The `holmes` container is gone; the gateway is bundled by default |
| TOPOLOGY.md says `down` stops "pod and host services" | It doesn't stop the flow worker or the OpenShell pod |
| TOPOLOGY.md says `test` checks "actuator last exit" | Wrong when flow is on |
| PLAN decision 4: "does not run a gateway in v1" | Contradicted by decision 10 (bundled) |
| Decision 5's rationale says HolmesGPT shares the pod | It no longer does |
| Decision 3 says AGENTS.md records the scoped `temporalio` exception | It doesn't; AGENTS.md still says "standard library only" |
| CONTRACT.md §2-§5 present AUTO-NOTIFY, undo, veto, graduation, "Learns" and the outcome metric as current | The code allows only APPROVE; undo is accepted but unread (guards.py:218); the others are absent |
| pyproject `packages=["sre_core"]` | Leaves `bridge`, `flow` and `observer` out of any wheel |

### Verdict

**Not in correct shape for multi-product adoption yet.** The approval and guard core (cards, runner.check, at-most-once, signed eval gate) is solid and tested. Around it:
- the deployment is a single-host macOS stack with stacked runtimes;
- there are two execution paths and two signers;
- one likely workspace defect breaks sandbox observability (H4);
- the lifecycle roles are incomplete;
- there is no adopter guide, example pack or end-to-end proof.

**Top 5 changes:**
1. Fix H4 (export the workspace in the wrapper and plists) and H6 (`down`/`test`/uninstall cover flow, the gateway and the sandbox). Prove H7 either way.
2. Collapse to one execution path and one signer. Remove `signer: bridge`. Park Temporal until AUTO-NOTIFY needs it. Replace `podman exec` IPC with an authenticated HTTP queue.
3. Pick one substrate. Run the bridge, monitoring and the actuator as workloads on the product's gateway cluster, with a Helm chart, so Podman/macOS becomes just "a local cluster" and Kubernetes/OpenShift is the same path.
4. Adopter kit: JSON Schema for `sre-pack/v2`, `examples/minimal-pack`, PACK.md and INSTALL.md, the E2 test in CI, semver tags with release notes, and an N-1 pack compatibility window.
5. Close R0 (D6-D9), run the eval inside the sandbox, and rewrite README, TOPOLOGY and CONTRACT §2-§5 to say what exists today versus what is planned.
