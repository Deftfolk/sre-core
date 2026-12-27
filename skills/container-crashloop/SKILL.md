---
name: container-crashloop
description: A container keeps restarting, exits, or is close to its memory limit (ContainerRestarting, ContainerNotRunning, ContainerMemoryNearLimit, CrashLoop).
---

# container-crashloop

## Workflow
1. `@@TOOL_PREFIX@@_ps` - which container, its state, restarts and exit code.
2. `@@TOOL_PREFIX@@_inspect <container>` - OOMKilled, exit code, restart count, finished time, mounts.
3. `@@TOOL_PREFIX@@_logs <container> 200` (or `@@TOOL_PREFIX@@_logs_since <container> 300 30m`) - the last error
   before each exit.
4. Prometheus: `increase(@@METRIC_PREFIX@@_container_restarts_total{container="<container>"}[1h])` and
   `@@METRIC_PREFIX@@_container_memory_bytes{container="<container>"} / @@METRIC_PREFIX@@_container_memory_limit_bytes{container="<container>"}`.
5. `deploy_history`: did a deploy just recreate it? A restart right after a deploy points at the release.
6. Conclude: the crash cause (out of memory, a dependency down, configuration, a bad release, an expired
   credential) and the blast radius. Exit 137 with OOMKilled true is memory; exit 137 without it is a kill.

## Synthesize Findings
Conclude from the evidence above in this reply format:
- **Summary:** one or two lines: what is broken, since when, which part of the product.
- **Diagnosis:** each finding marked `confirmed` (a tool output shows it; quote it), `likely` (one step short of
  proof; say what is missing) or `needs investigation` (name the tool call that would settle it).
- **Impact:** what stops or degrades for the product's users, in plain words.
- **Immediate mitigation (for a human):** the quickest safe step with the exact command. You never run it and never
  say it was done. If one specific write fixes it, request it with your write tool; an approver decides in chat.
- **Root-cause fix:** the lasting change and where it is made (usually a reviewed change in the product's repo).
- **Could not verify:** what you could not check, and why.
