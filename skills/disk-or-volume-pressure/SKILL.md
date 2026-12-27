---
name: disk-or-volume-pressure
description: A disk, volume or database is filling up or close to a limit (DiskFull, VolumeNearFull, DiskPressure).
---

# disk-or-volume-pressure

## Workflow
1. Prometheus: the filesystem or volume metrics named in the alert - how full, how fast (over 6 h).
2. `@@TOOL_PREFIX@@_ps` and `@@TOOL_PREFIX@@_logs <container> 200`: which containers write there; "no space left"
   errors.
3. A sudden step points at a backup, a log burst or an image pull; a steady climb at retention.
4. Conclude: what fills it, when it will be full at this rate, and the safe step (retention, pruning unused images,
   a bigger volume) - never deleting data without a human.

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
