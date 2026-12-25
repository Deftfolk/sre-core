> Research note, 2026-12-24. Produced by a research agent for the off-the-shelf rearchitecture (`docs/REMEDIATION-ROADMAP.md`); key claims spot-checked there. Vendor figures are vendor claims unless marked otherwise.

# Can AWX or AAP replace sre-core's actuator and approval path?

**Short answer:** AAP 2.6/2.7 can replace most of it with configuration plus three or four short playbooks. Upstream AWX is not a responsible base for this in December 2026. Some of sre-core's invariants change in kind. Approval would no longer happen by a reaction in chat, and a signed card would no longer prove that the text matches the action.

I checked these against the AWX, ansible-rulebook and aap-mcp-server source code on GitHub (cloned 2026-12-24) and against Red Hat pages. docs.redhat.com returned 403 to my fetches, so claims that rest only on those pages come from search excerpts and are marked as such.

## 1. Project status

- **AWX has made no release since 24.6.1 (2 July 2024).**
  - The README says "Releases of this project are now paused during a large scale refactoring" ([repo](https://github.com/ansible/awx), [releases](https://github.com/ansible/awx/releases)).
  - On 16 Nov 2026, commit #16803 "chore: remove release staging and publishing workflows" removed the release pipeline. I verified this with `gh api` against the repo's commit history.
  - The devel branch is very active. Many commits carry AAP ticket IDs, for example "AAP-98734 Enable SQL Server backend deployments" on 18 Dec 2026.
  - On 20 Jan 2026 Red Hat said the refactor was merged into devel. It gave no release date and said its goal "isn't to offer an exact replica of our commercial product for free" ([forum](https://forum.ansible.com/t/awx-modernization-moving-forward/45134)).
  - Users who built devel reported that LDAP, SAML and OIDC settings were gone. Authentication moved to django-ansible-base (same thread, 1 Apr). The UI was removed and is being rebuilt in ansible-ui ([forum](https://forum.ansible.com/t/awx-modernization-ansible-ui/45757)).
  - The last awx-operator release is 2.19.1 (Jul 2024), and the operator was dropped from OperatorHub ([forum](https://forum.ansible.com/t/upcoming-changes-to-awx-operator-installation-methods/7598)).
  - Install: Kubernetes through the operator only. The repo's docker-compose setup is a development environment.
  - Licence: Apache-2.0.
  - eda-server has no real releases (only demo tags). ansible-rulebook 1.3.2 (Sep 2026) and the ansible.eda collection 2.13.0 (Jul 2026) are released.
- **AAP:**
  - 2.7 went GA on 3 June 2026, with patches through at least 21 Sep ([release notes](https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.7/whats_new-overview_of_redhat_ansible_intro), search excerpt).
  - According to the same excerpts, 2.7 dropped the RPM installer (containerized and operator installs only), removed direct routes to the controller and EDA APIs (everything goes through the gateway), and requires 2.6 before upgrading.
  - 2.5 introduced the platform gateway. It is now the only place for SSO (LDAP, SAML, RADIUS and others) and tokens; controller tokens are deprecated ([2.5 release notes](https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.5/html/release_notes/new-features), excerpt).
  - 2.7 makes AAP an OIDC identity provider for HashiCorp Vault. Jobs get short-lived tokens scoped to the job and revoked afterwards ([blog](https://www.redhat.com/en/blog/whats-new-ansible-automation-platform-2-7)).
  - Lightspeed has been renamed: there is now an "automation coding assistant" and an "intelligent assistant" (same blog).
- **Automation orchestrator:**
  - GA as a paid add-on for AAP 2.7 or later ([blog, 21 Aug 2026](https://www.redhat.com/en/blog/unify-it-workflows-scale-new-automation-orchestrator-ansible-automation-platform)).
  - It adds a workflow canvas, "task agent nodes", and the promise that "nothing executes without explicit guardrails—like human approval".
  - Red Hat's prose never names Temporal. However, Red Hat ships an image called "automation-orchestrator-temporal-rhel9", titled "Automation Orchestrator Temporal Server" ([catalog](https://catalog.redhat.com/en/software/containers/ansible-automation-platform/automation-orchestrator-temporal-rhel9/6a22c67c5e9fd6fde490d929)). That it is built on Temporal is a strong inference.
  - That it requires OpenShift is unverified; it comes from a third-party summary only.
- **AAP MCP server:**
  - Tech preview in 2.6.4 ([blog, Feb 2026](https://www.redhat.com/en/blog/it-automation-agentic-ai-introducing-mcp-server-red-hat-ansible-automation-platform)). Search excerpts of the 2.7 docs say it is now GA.
  - Licence: Apache-2.0 ([repo](https://github.com/ansible/aap-mcp-server)).
  - **The "pre-approved job templates only" claim is false as stated.** The server has no allowlist of templates. Toolsets list API operations, writes need `allow_write_operations: true`, and whatever the user's token can do through RBAC is the real limit.
  - Its sample `job_management` toolset includes `job_templates_launch_create`, `ad_hoc_commands_create`, `job_templates_update` and `jobs_relaunch_create`.
  - The generated schema also exposes `workflow_approvals_approve_create` and `workflow_approvals_deny_create`.
  - The container image turns Segment telemetry on by default; set `enable_analytics: false` to stop it.

## 2. Capabilities mapped to sre-core's components (AAP; AWX code is the same where it exists)

| sre-core custom component | AWX/AAP feature | Verdict |
|---|---|---|
| Ansible actuator, run exactly as catalogued | Job template plus execution environment | Native |
| Catalog is the ceiling, typed parameters | Survey (text/int/float/choice, min/max; no regex). With a survey on and "prompt on launch" for extra vars off, undeclared variables are dropped (`_accept_or_ignore_variables` in `awx/main/models/mixins.py`) | Config |
| Approval card plus approver by account | Workflow approval node. Only users with the template's "Approve" role (or superuser) can act; the approving user is stored in `approved_or_denied_by` (`awx/main/models/workflow.py`, `access.py`) | Native |
| 30-minute expiry | Node `timeout`. On expiry, status becomes `failed` with `timed_out=True`; it never auto-approves (`scheduler/task_manager.py`) | Native |
| Single-use, deny wins | Approve and deny return 400 unless the node is pending, so the first decision wins (`api/views/__init__.py`). Neither is ever retried | Native, but the semantics change (see section 6) |
| Two-person rule (requester's own approval doesn't count) | The approve view does not check the launcher. Instead, give the requesting account (the bot) no Approve role | Config (RBAC); not enforced for humans who hold both roles |
| Approve or deny through the API | `POST /api/v2/workflow_approvals/{id}/approve/` and `/deny/` | Native |
| Card posted to chat | Approval notifications to Mattermost, Slack, webhook, PagerDuty and others (`awx/main/notifications/`). These are one-way: there are no buttons and no reaction approval | Config; approving inside chat would be a small custom bridge |
| Dry run | A node with `job_type: check` and diff before the approval node | Native |
| At most once in flight | `allow_simultaneous=false` queues runs per *template*, not per target, and queues rather than rejects | Config, coarse |
| Rate limit (1 per target per 6 h, 3 per day), loop breaker | Per target: the EDA condition `once_within: 6 hours` with `group_by_attributes` ([conditions.rst](https://github.com/ansible/ansible-rulebook/blob/main/docs/conditions.rst)). The daily cap and the loop breaker need a pre-check playbook node that queries the controller API for recent jobs | Per-target throttle is config; the rest is a small custom playbook |
| Confirm the alert still fires in Alertmanager | A playbook node using the `uri` module to call the Alertmanager API, placed after approval and before acting | Small custom playbook |
| Postcondition (resolved within 10 min, else failed and paged) | A playbook node that polls Alertmanager, plus a failure path to a PagerDuty notification | Small custom playbook plus config |
| Append-only audit | Activity stream and job events. Default cleanup is 120 days for jobs and 355 days for the activity stream (migration `0002`). Logs can be forwarded to Splunk, Logstash, Sumo or Loggly (`LOG_AGGREGATOR_TYPE`). The records live in Postgres, editable by an admin | Config; not tamper-evident unless the external sink is WORM |
| HMAC signature | Nothing equivalent; integrity comes from RBAC plus the database | Not possible; the mechanism is replaced |
| Identity | Gateway SSO and RBAC | Native (AAP) |
| Token that can "execute this one template only" | Tokens carry their user's permissions. Create a service user whose only grant is Execute on the chosen workflow templates (launching a workflow needs only `execute_role` on that workflow; see `WorkflowJobTemplateAccess.can_start`) | Config |
| Credentials hidden from the investigator | Credentials, the HashiCorp Vault lookup plugin and Vault OIDC (2.7) are injected into the execution environment at run time | Native |
| Alert-triggered start | EDA `alertmanager` source plus a `run_workflow_template` action (also available from the standalone `ansible-rulebook` CLI with a controller URL and token) | Native |

## 3. Wiring HolmesGPT in so the model only proposes

- **(a) MCP or HTTP toolset with launch only.** Viable, if launching the workflow counts as the proposal.
  - Run aap-mcp-server with a custom toolset: `workflow_job_templates_launch_create` plus read tools.
  - Back it with a service user that has Execute on approval-first workflow templates and nothing else: no job-template Execute, no ad hoc rights, no Approve role, no Admin.
  - RBAC, not the toolset, is the guard. A token that can launch the inner job template directly, run ad hoc commands, edit templates, or approve would bypass the approval. The default toolset exposes all of those.
- **(b) `frontend_tools` pause with a thin adapter.** This keeps HolmesGPT out of the call path entirely, but the adapter is custom code. It adds little over (a).
- **(c) EDA launches the workflow from the alert; HolmesGPT only adds evidence.** This is the cleanest arrangement for "the model never executes".
  - Pass a HolmesGPT summary as a survey variable shown in the approval notification. Doing that needs a small call, so this is inference.
  - The cost is that the model no longer chooses the action; the rulebook maps alert to workflow.
- Community MCP servers (sibilleb/AAP-Enterprise-MCP-Server, mancubus77, jd1306) are demos or personal projects. Prefer the official one.

## 4. Alternatives (brief)

- **Rundeck community** (v6.4.1, Dec 2026, Apache-2.0). Active. I found no official source saying approval steps exist in the community edition; that is unverified. Weaker fit.
- **StackStorm** (v3.9.0, Jan 2026). Alive, but slow. `core.ask` inquiries restrict responders by user or role; expiry is marked "timed out" and the workflow can branch to failure ([docs](https://docs.stackstorm.com/inquiries.html)). Workable, but a smaller community and more moving parts than AAP.
- **Argo Workflows** (v4.1.8). `suspend` plus a UI YES/NO input works, but `suspend.duration` *auto-resumes* on timeout ([docs](https://argo-workflows.readthedocs.io/en/latest/walk-through/suspending/)), so a timeout continues instead of failing. Approver identity is not documented. Kubernetes only. Poor fit for gated remediation.
- **Keptn.** Archived by the CNCF on 3 Sep 2025 ([CNCF](https://www.cncf.io/archived-projects/), [toc#1584](https://github.com/cncf/toc/issues/1584)). Rule out.
- **Robusta classic.** Active (0.57.0), but recent PRs removed Slack callback buttons and restrict command-running actions to configured playbooks ([#2244](https://github.com/robusta-dev/robusta/pull/2244), [#2230](https://github.com/robusta-dev/robusta/pull/2230)). It has no approval workflow. Rule out for this job.
- **Ascender** (CIQ's AWX rebuild, 25.7.3, Dec 2026) and **Semaphore UI** (v2.20.26). Both are released and alive. A third-party source says Ascender is being rewritten in Go; unverified.
- **Temporal** (covered by the other agent). It gives durable waits for human signals, but approvers, RBAC, the UI and the executor would all be your own code. The AAP orchestrator appears to package exactly that, as an add-on.

## 5. Operating cost

- AWX needs Kubernetes, the operator and Postgres. With no releases and known CVEs in 24.6.1 (third party: [Kestra](https://kestra.io/resources/infrastructure/awx-release-status), not neutral), you would be running unreleased devel builds.
- The AAP "container growth topology" is one RHEL 9.4+/10 VM with rootless Podman and 16 GB RAM or more ([Red Hat](https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.6/plan-ref_cont_a_env_a), excerpt). It is not macOS. sre-core products run single-host on macOS with Podman, so they would need a RHEL VM, which means Podman machine or a separate host (inference).
- For enterprises, the AAP subscription is the realistic path. For the small or macOS products, AWX or AAP is heavier than the whole system it would replace (inference).

## 6. Bottom line

AAP can replace the actuator, the catalog, the approval store, approver identity, expiry, credentials and audit.

**Would remain custom:**
1. A pre-check playbook for the daily cap and the loop breaker.
2. An Alertmanager "still firing" playbook.
3. A postcondition playbook that polls Alertmanager.
4. Optionally, a Mattermost approve bridge, only if approval must stay in chat.

These are YAML playbooks, not Python services.

**Invariants:**
- **Kept:** the model proposes and never executes (with RBAC as in section 3); expiry fails and never approves; at most once with no retry; Alertmanager confirmation (via playbook); an approver identity per decision; credentials hidden from the investigator.
- **Changed:**
  - "Deny wins" becomes "the first decision wins". AWX rejects a deny that arrives after an approve.
  - Two-person rule: requester ≠ approver holds only by RBAC separation, not by a check.
  - Concurrency is per template, not per target.
  - The audit trail moves to a mutable database plus an external sink.
- **Lost:**
  - Approval by reaction inside chat, unless you build the bridge.
  - The HMAC-signed card whose text equals the action. Integrity rests on AAP's RBAC and database instead.
  - The per-product signature domain.

**Recommendation:** use AAP for enterprise products. Do not adopt AWX now, since it has no releases.
