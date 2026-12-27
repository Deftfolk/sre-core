# SRE agent contract (stack-agnostic)

Every stack that runs the HolmesGPT SRE agent carries this file unchanged and keeps HolmesGPT consistent:
autonomy covers investigation AND remediation, and a human decides every critical action. Each stack maps
its own actions, critical decisions and gates onto it in a separate file, and enforces the invariants below
with conformance tests.

## 1. Roles (never blurred)

- **HolmesGPT investigates and proposes.** It runs as upstream ships it, with every toolset it has; read-only rests
  on what it can reach, not on which tools are switched on: read-only credentials, the sandbox's egress policy (read
  methods only, per host and per binary), and the bash toolset always off. No write credential, no
  container-runtime socket, no HMAC key.
  It always runs in an OpenShell sandbox, in the `sre` workspace of the stack's gateway (since 1.0): credentials only as
  placeholders (the one real value it holds is the key its own API checks on incoming requests), egress
  deny-by-default and allow-listed per binary, a read-only filesystem but /tmp. It may veto
  an automatic action; it never authorizes one.
- **A deterministic actuator acts.** The only component that changes anything: it re-checks every gate at
  execution time, runs each action at most once (a `started` record before acting), and posts the outcome.
- **A human decides critical actions** — by a signed, single-use, expiring approval in the stack's chat,
  verified by the actuator against the chat server itself (never against a relay).
- **Deploy/config changes go through the stack's one idempotent Ansible path** (`--check`/diff first, then
  apply, then the stack's verification); a re-run with the same inputs reports `changed=0`.

## 2. Autonomy levels (one vocabulary everywhere)

| Level | Meaning | Examples (any stack) |
|---|---|---|
| OBSERVE | investigate, explain, recommend | every alert, every question |
| AUTO-READ | automatic, read-only | re-investigate, re-run a probe, a delayed second post-deploy verdict |
| AUTO-NOTIFY | the actuator acts without an approval, then posts the outcome; a ❌ within 30 min runs the undo where one exists | restart a crash-looping NON-critical service; roll back a non-schema release the stack itself just deployed when its deterministic tests fail; re-apply already-approved config (drift); cleanup that never touches data |
| APPROVE | a human approves each execution (signed card) | anything on the stack's critical list |
| NEVER-AUTO | only a human runs it (no automatic or card path) | data/volumes, restores, secrets, schema-crossing rollbacks, model or eval-gate changes |

**Critical = APPROVE or NEVER-AUTO, always.** Each stack lists its critical decisions explicitly (money or
customer-facing paths, data, security, the alerting path itself, autonomy changes). Changing an
action's level is itself a critical decision.

## 3. Guards on every AUTO-NOTIFY action (in the actuator's code; config can only narrow them)

1. **Trigger:** a named alert the actuator itself confirms firing in Alertmanager for ≥ N minutes. Free
   model text never triggers an action.
2. **Grounded veto:** if a grounded HolmesGPT investigation (≥ 1 tool call returned data) answers
   `action: none|escalate`, the action does not run. If HolmesGPT is unavailable, the deterministic policy
   still applies.
3. **Rate limits:** ≤ 1 per target per 6 h, ≤ 3 per day per stack (counted from the actuator's audit log).
4. **Loop breaker:** the same alert again within 1 h of an automatic action drops that action to APPROVE
   until a human resets it, and pages.
5. **Preconditions:** no deploy in progress or in the last 15 min; kill switches absent; the stack's time
   windows and business gates.
6. **Postcondition:** the alert resolves or the probe is green within 10 min; otherwise `failed`, a critical
   page, never a retry.
7. **Graduation (APPROVE → AUTO-NOTIFY):** per action and target, evidence from the audit log (≥ 10 approved
   executions, 0 failed, 0 rolled back in 30 days), then the human's ✅ on the level change.

## 4. HolmesGPT at its peak (both stacks)

- One HolmesGPT release pinned by digest in each stack; skills one per alert family with the identical
  on-call reply format; every alert routes to a skill; every metric a rule uses exists (lint).
- **Proposes** through the bridge's frontend tools (HolmesGPT ≥ 0.50 `frontend_tools`: the stream pauses,
  the bridge validates and signs the card); returns a structured veto for automatic actions.
- **Learns:** after each resolved incident with an action, a postmortem and a draft frozen eval case for
  human review; new playbooks are proposed as issues, never applied.
- **Eval gate:** any change to prompts, skills or toolsets needs `eval ≥ 80%` (majority of 3 runs per case)
  before it deploys.

## 5. Shared interfaces

- Read-only observer on the host (bearer token, redacted, this stack's pods only): `/v1/ps`, `/v1/inspect`,
  `/v1/logs`, `/v1/sandboxes`, `/v1/sandbox-logs`, `/v1/sandbox-denials`.
- Sandbox health metrics `*_sandbox_ready`, `*_sandbox_restarts_total`, `*_sandbox_denials_15m` and the
  alerts SandboxNotReady, SandboxRestarting, SandboxPolicyDenials (sustained), OpenShellUnreachable → skill
  `agent-sandbox`.
- Action outcome metric `*_action_outcomes_total{action,level,outcome}`; audit log of every proposal,
  approval, execution and undo.
