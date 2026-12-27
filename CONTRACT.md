# SRE agent contract (stack-agnostic)

Every stack that runs the HolmesGPT SRE agent carries this file unchanged. Since sre-core 3.0 the agent is
HolmesGPT as upstream ships it: it investigates and remediates with its own tools. A human approves every write,
in the stack's chat. sre-core is the integration around it, not a second agent.

## 1. Roles (never blurred)

- **HolmesGPT investigates and remediates.** It runs as upstream ships it, with every toolset it has, always in an
  OpenShell sandbox in the `sre` workspace of the stack's gateway. Credentials are placeholders: the supervisor adds
  the real value in one header, on one host. Egress is deny-by-default, read methods only, per host and per binary,
  except where the stack's remediation tool needs its own endpoint. The bash toolset is always off.
- **HolmesGPT's writes go through its upstream tool approval.** A write tool (for example the Kubernetes
  Remediation MCP server's `run_kubectl_command`) pauses the stream before it runs. Nothing runs without an
  answer, and HolmesGPT signs each pending call so a client cannot approve a call it never proposed
  (`HOLMES_APPROVAL_SIGNING_KEY`).
- **A human decides every write, in the stack's chat.** The bridge posts the paused calls as one top-level card
  from its own bot, in the decisions channel, stating each tool and what it does. It re-reads the card and its
  reactions from the chat server itself (never a relay, never the websocket event). Only an approver's
  reaction, by account ID, counts. A deny from any approver wins. A card that was edited, deleted, posted by a
  webhook or by another account, or moved into a thread approves nothing. Each pause is answered once.
- **The kill switch refuses every write.** While the stack's kill switch file exists, a pause is denied without
  a card, and a check mark on a card already posted is denied at the moment it is read.
- **What a write can reach is the remediation tool's own scope.** Its ServiceAccount, RBAC and allow-lists are
  the ceiling. A stack grants only what it is willing to have approved one call at a time.
- **Deploy/config changes go through the stack's one idempotent Ansible path** (`--check`/diff first, then
  apply, then the stack's verification); a re-run with the same inputs reports `changed=0`.

## 2. Autonomy levels (one vocabulary everywhere)

| Level | Meaning | Today |
|---|---|---|
| OBSERVE | investigate, explain, recommend | every alert and every question |
| APPROVE | HolmesGPT requests a write; an approver allows each call on its card | every write HolmesGPT's tools can make |
| NEVER-AUTO | only a human runs it, outside the agent | what the remediation tool's scope does not grant: data, restores, secrets, schema changes, policy edits |

There is no automatic write. A write that runs without an approval is a contract change (a major version).

## 3. Guards

1. **One approval per write.** Every paused call is decided on its card; nothing is approved in bulk or ahead.
2. **Deny wins.** One approver's cross denies every call on the card.
3. **Kill switch.** Present: every write is denied, before the card and again when the decision is read.
4. **No approver, no write.** Without a bot, a decisions channel and at least one approver account ID, every
   write is denied.
5. **Scope.** The remediation tool's credentials and allow-lists bound what any approval can do.

## 4. HolmesGPT at its peak

- One HolmesGPT release pinned by digest in each stack; skills one per alert family with the identical on-call
  reply format; every alert routes to a skill; every metric a rule uses exists (lint).
- Every tool call of an investigation is recorded with the investigation, so an answer can be checked against
  its evidence.
- **Eval gate:** any change to prompts, skills or toolsets needs `eval ≥ 80%` (majority of runs per case)
  before it deploys.

## 5. Shared interfaces

- Read-only observer (bearer token, redacted, this stack's workloads only): `/v1/ps`, `/v1/inspect`, `/v1/logs`,
  `/v1/sandboxes`, `/v1/sandbox-logs`, `/v1/sandbox-denials`, and the stack's plugin views.
- Sandbox health metrics `*_sandbox_ready`, `*_sandbox_restarts_total`, `*_sandbox_denials_15m` and the alerts
  SandboxNotReady, SandboxRestarting, SandboxPolicyDenials (sustained), OpenShellUnreachable → skill
  `agent-sandbox`.
