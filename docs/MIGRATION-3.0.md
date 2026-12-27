# Migrating to sre-core 3.0

3.0 makes the agent HolmesGPT as upstream ships it, for remediation as well as investigation. HolmesGPT fixes
what it can with its own tools (on Kubernetes and OpenShift, upstream's Kubernetes Remediation MCP server). Every
write pauses in HolmesGPT's upstream tool approval, and the bridge answers it from Mattermost after an approver
reacts on a card. sre-core's own actuator, action catalog, signed proposal cards, guards, executors and Temporal
workflow are removed. `CONTRACT.md` changed, which makes this a major version.

## What changes for a pack

- **Remove `actions`** (`catalog`, `signer`, `plugins`) and the catalog file. There is no catalog: what a write can
  reach is the remediation tool's own scope (its ServiceAccount, RBAC and allow-lists).
- **Move `actions.plugins` to `observer.plugins`.** A plugin may register only `collector` (a read-only view) and
  `metric` (a gauge). `registry.executor`, `gate`, `setting` and `card_line` raise a clear error.
- **Remove `flow`, `paths.playbooks` and the playbooks**, `chat.proposal_prop` and `chat.bots.actuator`. Chat setup
  creates only the agent's bot; its token is the one that posts cards.
- **To remediate on Kubernetes or OpenShift:** deploy upstream's Kubernetes Remediation MCP server with the scope
  you accept, add it under `holmes.config.mcp_servers`, and add its endpoint to `sandbox.egress`.
- **Podman products:** no upstream tool restarts a Podman container. Holmes investigates and recommends; a human
  runs the fix.
- **Skills that called `propose_*` tools:** ask for the write with the remediation tool instead (for example a
  `kubectl rollout restart` of a named Deployment), or recommend the command for a human. A sandbox start goes
  through the OpenShell CLI, so it is a human's step.
- **Eval cases:** `expect.proposal` becomes `expect.write` (`false`: no write may be requested). A case's own
  `catalog` is gone.

## What the install does on the next run

- Generates `holmes_approval_key` in the secrets directory and starts HolmesGPT with
  `ENABLE_CHAT_API_TOOL_APPROVAL=true` and `HOLMES_APPROVAL_SIGNING_KEY` (approvals survive a restart).
- Stops and removes the 2.x `sre-actuator` and `sre-flow-worker` launchd jobs. Temporal's containers leave the pod;
  its data on the volume is left in place and can be deleted by hand.
- `actions_hmac_key`, `temporal_db_password` and `actuator_chat_token` are no longer read; delete them when the 2.x
  release is no longer needed for a rollback.
- The rendered config, prompts and skills change, so the eval gate's checksum changes: re-run the eval, then the
  install.
