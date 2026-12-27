---
name: synthetic-probe-failing
description: A synthetic HTTP probe of a workload has been failing (SyntheticProbeFailing).
---

# synthetic-probe-failing

## Workflow
1. `probe_success` and `probe_http_status_code` by `workload` - which ones fail and how. Status 0 means no answer;
   5xx means the app answers but fails; an unexpected 3xx/4xx means routing or auth changed.
2. `probe_duration_seconds`: slow but up, or timing out?
3. If every workload fails at once, suspect the probe itself, not the product.
4. `@@TOOL_PREFIX@@_ps` and `@@TOOL_PREFIX@@_logs <container> 200` for the failing workload.
5. Over 6 h (step 1m): flapping or a clean break? Compare with `deploy_history`.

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
