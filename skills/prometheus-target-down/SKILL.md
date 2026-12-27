---
name: prometheus-target-down
description: A Prometheus scrape target is down or failing (TargetDown, ScrapeTargetFailing).
---

# prometheus-target-down

## Workflow
1. `execute_prometheus_instant_query` with `up == 0` - which job and instance.
2. `@@TOOL_PREFIX@@_ps`: is the container behind it running? `@@TOOL_PREFIX@@_logs <container> 200` for errors.
3. A target up but failing: authentication (401), a changed port, or the metrics path moved.
4. Conclude: the workload is down (see container-crashloop) or only its metrics endpoint is.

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
