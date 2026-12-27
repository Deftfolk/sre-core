---
name: sre-self-health
description: "The SRE agent's own parts are unhealthy: the bridge stalled or failing investigations, the daily cap used up, the observer down, or the alerting pipeline failing (SreBridgeStalled, SreInvestigationsFailing, SreDailyCapReached, ObserverDown, AlertmanagerNotificationsFailing, PrometheusCannotNotify)."
---

# sre-self-health

## Workflow
1. Prometheus: `up` of the bridge, the observer and the probes - which part cannot be scraped.
2. The bridge: `@@METRIC_PREFIX@@_bridge_last_tick_timestamp_seconds` (time() minus it should stay small),
   `@@METRIC_PREFIX@@_bridge_disabled` (1 = the kill switch: intended idling), `@@METRIC_PREFIX@@_bridge_tick_errors_total`,
   `@@METRIC_PREFIX@@_bridge_investigations_total` by outcome, `@@METRIC_PREFIX@@_bridge_daily_cap_reached`.
3. If HolmesGPT errors rise: the model endpoint (skill model-endpoint-troubleshooting) and, when you run in a
   sandbox, `openshell_sandboxes` and `openshell_sandbox_logs`.
4. The observer: `@@METRIC_PREFIX@@_observer_podman_up` and `@@METRIC_PREFIX@@_observer_launchctl_up`; if it is
   down, your container tools fail - say so and rely on Prometheus.
5. The alerting pipeline (a page may not have reached anyone - say so first):
   `rate(alertmanager_notifications_failed_total[10m])` by integration, `rate(prometheus_notifications_dropped_total[10m])`,
   `increase(prometheus_rule_evaluation_failures_total[10m])`, `prometheus_config_last_reload_successful`.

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
