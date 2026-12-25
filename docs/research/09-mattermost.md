> Research note, 2026-12-24. Produced by a research agent for the off-the-shelf rearchitecture (`docs/REMEDIATION-ROADMAP.md`); key claims spot-checked there. Vendor figures are vendor claims unless marked otherwise.

> **Correction (re-checked in `mattermost/mattermost` `server/channels/app/post.go`):** on the regular update path, the new props (attachments, and so buttons) are copied before the edit check, and lines 1152-1154 set `EditAt` when attachments or files change. So removing buttons by editing attachments **does** mark the card edited. That conflicts with sre-core's "unedited card" check, and sre-core's existing `edit_at` check already catches attachment edits. The note's section 3 claims to the contrary, and the suggested hardening, are wrong.

# Mattermost build-vs-adopt for sre-core (as of 2026-12-24)

To answer your question directly: yes, `docs/BUILD-VS-ADOPT.md` gave Mattermost only two sentences. Below I fill that gap. I checked documentation and the source code at these commits:
- `mattermost/mattermost` @ `c04cbd5d33` (call it **MM**)
- `mattermost-plugin-playbooks` @ `6ebf4603b9` (**PB**)
- `mattermost-plugin-agents` @ `8693c3b220` (**AG**)
- HolmesGPT @ `0075c46`

Current releases: server v12.2.1 (2026-12-16), Playbooks v2.13.0, Agents v2.16.0, HolmesGPT 0.50.0. All three plugins have `min_server_version` 12.0.0. Where a statement is my own reasoning rather than something I read, it is marked *inference*. I did not edit any files.

## 1. Editions and licensing

| | Team Edition | Entry | Professional | Enterprise / EA |
|---|---|---|---|---|
| Licence | Open source, "under 250 users, no SSO" | Free, but under a commercial licence; "all Enterprise Advanced features" with caps; under 50 users; community support only | Paid | Paid |
| Playbooks | **None.** Support ended in v11. The v2 plugin won't start without a Professional licence (PB `server/plugin.go:114-119`) | Yes, capped at **5 active runs/month** | Yes: runs, timeline, retrospectives | Adds stats, private and conditional playbooks, attributes (PB `server/enterprise/license.go`) |
| Agents | Direct messages only, 1 agent, 1 LLM service | Treated as Enterprise (AG `enterprise/license.go` `LevelFor`); capped at **250 queries/month** | Agents in channels, access controls, 3 agents | Remote MCP, tool-approval policies, more than one LLM service |
| Calls | 1:1 only, 40 minutes | 1:1 only, 40 minutes | Group calls | Recording and transcription |
| Message priority / acknowledgement | No | Yes | Yes | Yes |

Sources:
- Editions page: https://docs.mattermost.com/product-overview/editions-and-offerings. It says of Entry's caps: "Limits will take effect in a future release". I found no code that enforces them; the server only defines `LicenseLimits.PlaybookRuns` (MM `server/public/model/license.go:102-109`).
- Playbooks licensing: https://forum.mattermost.com/t/clarification-and-update-on-the-playbooks-plugin-v11/25192 (2025-09-08), and https://docs.mattermost.com/administration-guide/upgrade/important-upgrade-notes ("Playbooks has stopped working for Team Edition", v11.0).
- Entry ranks at the top licence tier (`EntryTier = 30`, MM `license.go:43`), so it passes every Professional and Enterprise check.
- Calls: https://docs.mattermost.com/deployment-guide/calls/calls-deployment-guide
- Message priority: https://docs.mattermost.com/end-user-guide/collaborate/message-priority.html

What this means for sre-core (*inference*): Entry's 10,000-message history cap and 5 runs a month can't hold one run per alert fingerprint. Realistically, using Playbooks means **Professional or higher**. I did not check list prices.

## 2. Playbooks

**Status:** actively maintained. The repo is Apache-2.0, except `server/enterprise`, which is source-available (PB `README.md:37`). It is pre-packaged for paid tiers only.

**What it offers:**
- **Runs over REST.** `POST /plugins/playbooks/api/v0/runs` with a bot token (PB `server/api/playbook_runs.go:71`, `api.yaml:198`).
- **Status updates, timeline, retrospective.** Status updates go to `POST …/status`. Manual timeline events go to `POST …/timeline` (`:118`, `:122`); the timeline needs Professional (`:584`). A retrospective can be written and published through `POST …/retrospective` and `…/publish` (`:175-176`).
- **Checklists.** Items can carry a slash command that runs as the user who clicks it (PB `server/app/playbook_run_service.go:3307-3312`). Items can also carry an `ai_prompt`, which opens a draft in an Agents chat (PB `webapp/src/components/checklist_item/ai_action.tsx`).
- **Outgoing webhooks** fire on run creation and on status updates. They are **unsigned**: a plain POST (PB `playbook_run_service.go:5820-5849`).

**What it doesn't offer:**
- No incoming-webhook trigger and no idempotency key. The keyword "signal" only *prompts* someone to start a run. Alertmanager therefore can't start runs itself: the bridge has to keep the fingerprint→run ID map and call the API.

**Fit for sre-core:**
- **GitHub incident records:** Playbooks can replace them on Professional or higher.
- **Incident timeline gap:** filled natively. Status updates and checklist events land on the timeline.
- **Postmortem drafting gap:** partly filled. There is a retrospective template and an API to write it, but no built-in AI drafting. HolmesGPT would draft the text and the bridge would post it.
- **Getting HolmesGPT findings into a run:** the bridge posts them to the run channel or as a status update. A checklist item such as `/sre investigate …` still calls `slash.py`.

## 3. Buttons and dialogs as the approval mechanism

**What the server sends on a click:** a `PostActionIntegrationRequest` with `user_id`, `post_id`, `channel_id`, `team_id`, `trigger_id` and `context` (MM `server/public/model/integration_action.go:427-439`).

**Can the clicker be trusted?** Yes. `user_id` comes from the clicker's session (MM `server/channels/app/integration_action_setup.go:87-90`), so a clicker can't spoof it.

**Can the receiver authenticate the server?** Not by default:
- External URLs get **no signature and no secret header** (MM `integration_action.go:148-156`). Mattermost's own advice is to put a token in `context`, which is never shown to clients (MM `integration_action.go:1431-1442`; https://docs.mattermost.com/developers/integrate/plugins/interactive-messages).
- Only URLs under `/plugins/...` receive a server-set `Mattermost-User-Id` header (MM `integration_action.go:329`). Using that means writing a Go plugin, which is custom code.
- Anyone holding a webhook URL, or any user posting through the API, can create a look-alike button aimed at your URL. The receiver still has to fetch the post and check that the bot wrote it and that `from_webhook` is not set.

**Editing the card after a click:** an update changes `edit_at` only when the *message text* changes (MM `server/channels/app/post.go:1063-1066`). Removing the buttons through props alone keeps `edit_at == 0`, so it does not trip sre-core's "unedited" check. The flip side (*inference*): sre-core's `edit_at` check misses edits to attachments or props. It is safe today only because the card's text check covers the message.

**Guarantees compared with today's reactions:**

| Guarantee | With buttons |
|---|---|
| Approver identity | Unchanged |
| Card text equals the signed action | Unchanged |
| Posted by the bot, not a webhook | Unchanged, but only if the receiver checks |
| Deny wins | Moves to the receiver |
| Single use | Moves to the receiver |
| 30-minute expiry | Moves to the receiver |
| Approval readable from Mattermost | **Lost** |

The real loss is the last row. A click is not stored in Mattermost the way a reaction is. Today the actuator reads the decision from Mattermost and "never from the bridge" (`sre_core/actuator.py:220-221`, `bridge/lib/approvals.py:1-7`). With buttons, the actuator would have to trust whichever process received the click, or run its own exposed endpoint. *Inference:* that weakens invariant 1.

Newer formats (`mm_blocks` behind the `MmBlocksEnabled` flag at MM `feature_flags.go:179-180`, and markdown `mmaction://` links) follow the same security model (https://docs.mattermost.com/developers/integrate/reference/markdown-actions).

**Off-the-shelf approval tools:** none fit.
- MattermostFederal's `request-hub` and `channel-requests` approve Mattermost objects only (https://github.com/MattermostFederal/mattermost-plugin-request-hub).
- Agents tool approval accepts only the conversation's original requester (AG `conversations/tool_approval.go`, `ErrNotRequester`).

## 4. Agents plugin as the chat front end

**Backend:** it has an `openaicompatible` service type (AG `llm/service_types.go:8`). HolmesGPT serves only `/api/chat`, `/api/model`, `/api/info` and health checks; it has no OpenAI-compatible endpoint and no MCP server (holmesgpt `server.py`). I found no existing shim (search, unverified beyond that). So it needs an adapter: chat-completions in, HolmesGPT `/api/chat` behind, with streaming, set up with the agent's `disableTools` option (AG `llm/configuration.go:179`). *Inference:* about 150–300 lines.

**MCP route:** exposing HolmesGPT as a remote MCP tool needs Enterprise or Entry (AG `enterprise/license.go`, `CapRemoteMCP`). It would also put a second LLM, with its own Mattermost tools, in front of HolmesGPT. The built-in Mattermost tools are available at every licence level; state-changing ones need Enterprise. *Inference:* HolmesGPT itself stays read-only, but the chat surface would no longer be read-only unless tools are restricted to an allowlist (`EnabledMCPTools`) or turned off. The shim route avoids this.

**Edition:** on Team Edition it works in direct messages only. @mentions in channels need Professional (AG `conversations/turn_policy.go:93`).

**What it replaces:** `websocket.py` entirely, and most of `conversations.py`. These move into the shim: the guardrails (kill switch, rate limits, one HolmesGPT run at a time), the history rules, and seeding a thread with its incident's investigation. The access checks move to Agents access controls, which need Professional.

## 5. Other Mattermost pieces

- **Alertmanager plugin:** community-maintained, Apache-2.0, active. It manages webhooks and runbooks and can create silences (sysadmin only) (https://github.com/mattermost-community/mattermost-plugin-alertmanager).
- **Boards:** community-supported but still shipped (repo active).
- **GitHub, ServiceNow plugins:** no licence check found in the code.
- **Jira plugin:** connecting more than one Jira instance needs Professional (`mattermost-plugin-jira` `server/instances.go:152`).
- **PagerDuty, Grafana:** no maintained official plugin found.
- **Webhook posts vs bot posts:** they can be told apart reliably. Webhook posts always get `from_webhook=true` (MM `server/channels/app/webhook.go:440`), and the server removes the `from_*` markers from posts made through the regular API (MM `server/public/model/post.go:647-679`; already the case in v10.11). The exception is Shared Channels (federation), which keeps those markers.

## 6. Verdicts

| sre-core module | Mattermost feature | Edition | Verdict | Custom code left |
|---|---|---|---|---|
| `paging.py` (134) | Alertmanager `mattermost_config`; message priority and acknowledgement | Any (acknowledgement needs Entry or higher) | **Replace** | ~0–40 (reaction-based acknowledgement, if kept) |
| `websocket.py` (122) | Agents plugin | Team (DMs only) or Professional | **Replace** | 0 |
| `conversations.py` (490) | Agents plugin plus a shim | Professional for channels | **Partially** | Shim ~150–300, plus ~60 for the reaction listener |
| `slash.py` (136) | Agents chat; checklist slash commands | — | **Partially** (drop `/sre`, or keep it for checklists) | 0–136 |
| `github.py` (220) | Playbooks REST | Professional or higher | **Replace** (or keep on Team Edition) | ~80 (Playbooks client) |
| `incident.py` (330) | Playbooks runs, timeline, retrospective | Professional or higher | **Partially** | ~250 (fingerprint→run mapping, queue) |
| `actuator.py:167-304`, `cards.py`, `approvals.py` | None suitable | — | **Keep custom** | ~720 (unchanged) |
| `chatops.py` (156) | — | — | **Keep** (add playbook setup) | ~180 |

**Approval invariant:** unchanged. Keep reactions as the record of approval, and use buttons only as convenience, if at all. One small hardening worth considering: also reject cards whose props or attachments were modified.

**What remains (*inference*):** about 1,300–1,600 of roughly 2,300 lines of Mattermost-related code, a cut of about 35–45%.

**Cost:**
- Playbooks and Agents in channels mean Professional or higher.
- MCP and tool policies mean Enterprise.
- Entry is free, but its caps (5 runs a month, 250 queries a month, 10,000 messages of history, under 50 users) and community-only support rule it out for alert-driven use.
- Staying on Team Edition means: keep GitHub issues, use Agents in direct messages only, and keep the shim.

I did not verify list prices, or when Entry's limits will start being enforced.
