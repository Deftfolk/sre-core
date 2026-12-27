---
name: model-endpoint-troubleshooting
description: The model endpoint is down, a model is not served, or tool calls fail (ModelEndpointDown, ModelNotServed, ModelToolCallFailing).
---

# model-endpoint-troubleshooting

## Workflow
1. Prometheus: the model probe's metrics (endpoint up, model served, tool call ok) by model - which model, since when.
2. Over the last 24 h (step 5m): did a model disappear from the catalogue, or did the endpoint go down for all?
3. Logs of the consumer that failed (`@@TOOL_PREFIX@@_logs <container> 200` or `openshell_sandbox_logs <name> 200 1h`):
   401 means a credential (expired or rotated), 404 means the model name is not served, timeouts mean capacity.
4. You yourself run on a model: say if the default model is the one missing.
5. Conclude: endpoint down, model removed, credential rejected, or capacity; which consumers are affected.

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
