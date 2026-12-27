---
name: host-job-failing
description: A host job (a launchd agent) failed, stopped reporting, or is not loaded (HostJobFailing, HostJobStale, HostJobNotLoaded).
---

# host-job-failing

## Workflow
1. Prometheus: `@@METRIC_PREFIX@@_host_job_last_exit_status`, `@@METRIC_PREFIX@@_host_job_running` and
   `@@METRIC_PREFIX@@_host_job_loaded` by `label` - which job, its last exit status (negative = a signal).
2. `time() - @@METRIC_PREFIX@@_host_job_last_success_timestamp_seconds{label="<label>"}` against
   `@@METRIC_PREFIX@@_host_job_stale_after_seconds` - stale, or failing now?
3. `@@METRIC_PREFIX@@_host_job_busy_until_timestamp_seconds`: a long cycle that is still allowed to run is not stale.
4. The job's own metrics (its textfile families) say what it was doing; `deploy_history` says whether a deploy
   changed it.
5. Conclude: which job, since when, the likely cause (a dependency down, a credential, a lock held, the host asleep).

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
