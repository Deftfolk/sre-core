---
name: agent-sandbox
description: An agent's OpenShell sandbox is not Ready, keeps restarting, keeps hitting policy denials, or the gateway is unreachable (SandboxNotReady, SandboxRestarting, SandboxPolicyDenials, OpenShellUnreachable).
---

# agent-sandbox

## Workflow
1. `openshell_sandboxes` - phase, restart count and last termination of every sandbox. Ready with 0 restarts is
   healthy; `MainProcessExited` with a status code means the agent itself exits.
2. If every sandbox looks wrong, the platform is down: `@@TOOL_PREFIX@@_ps` and `@@TOOL_PREFIX@@_logs` of the
   container that runs the gateway.
3. `openshell_sandbox_logs <name> 200 1h` - the supervisor's view: policy loaded, the main process exit,
   provider or credential refresh errors.
4. `openshell_sandbox_denials <name> 1h` - what the agent tried and was refused (host:port, method, path, program).
   Sustained denials to one new destination after an image change: the policy needs a reviewed update. Denials
   to many unrelated hosts: the agent is being steered (prompt injection) - say so plainly.
5. Conclude: platform or one sandbox; cause (agent crash, credential refresh, policy change, image change).
   A sandboxed agent's old pod is stopped on purpose: never report that as an outage.

## Synthesize Findings
Conclude from the evidence above in this reply format:
- **Summary:** one or two lines: what is broken, since when, which part of the product.
- **Diagnosis:** each finding marked `confirmed` (a tool output shows it; quote it), `likely` (one step short of
  proof; say what is missing) or `needs investigation` (name the tool call that would settle it).
- **Impact:** what stops or degrades for the product's users, in plain words.
- **Immediate mitigation (for a human):** the quickest safe step with the exact command. You never run it and never
  say it was done. If a guarded action fits (the product's catalog), say an approver can approve its card.
- **Root-cause fix:** the lasting change and where it is made (usually a reviewed change in the product's repo).
- **Could not verify:** what you could not check, and why.
