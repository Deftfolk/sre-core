> Independent adversarial audit, 2026-12-25 (main @ 3bfe1ce). Findings were spot-checked before acting; fixed items: H4 (babccc0), H6 (1597037), security 1-3/5/7a (1c5b3c6). One claim was wrong: AGENTS.md does record the temporalio exception.

## sre-core adversarial trace (HEAD 3bfe1ce; `pytest`: 199 passed, 1 skipped. The skip is all of `test_flow.py`, because temporalio is not installed)

### 1. Investigation path: real, but it polls
**What triggers it (CONFIRMED):** polling only. `bridge/main.py:251-255` runs `tick` every `LOOP_SECONDS` (120 s, `config.py:126`). `incident.fetch_alerts` makes a GET to `/api/v2/alerts` (`incident.py:73-80`). There is no webhook receiver; `REMEDIATION-ROADMAP.md:78` admits it.

**Flow (CONFIRMED):**
- `plan()` opens one GitHub issue per fingerprint (`incident.py:31-70, 221-234`).
- At most 2 HolmesGPT runs per tick, retried 3 times (`incident.py:265-317`).
- In actuator-signer mode the run uses `run_holmes_proposing`: SSE plus `frontend_tools` (`llm.py:128-151`, `proposals.py:140-184`). Otherwise it is a plain `/api/chat` call (`llm.py:91-125`).
- The answer becomes an issue comment (`incident.py:318`), then a Mattermost summary (`:321`) and a handoff (`:323`).

**What the model can see (CONFIRMED):** `templates/holmes/toolsets/core.yaml`, GET-only curl calls for:
- the observer: ps, inspect, logs, stats, deploy history and test report;
- OpenShell sandbox phase, logs and denials;
- Alertmanager;
- Prometheus, plus the pack's built-ins.

Every other built-in is off (`config.yaml:17-30`).

**Wiring checks:**
- **Consistent (CONFIRMED):**
  - The bridge sets `HOLMES_URL=https://sre--holmesgpt--api.openshell.localhost:<gateway_port>` (`main.yml:38`, `pod.yaml.j2:47`), and a `hostAliases` entry points that name at `host_gateway_ip` (`pod.yaml.j2:23-27`).
  - `SSL_CERT_FILE` is the image's roots plus the gateway CA (`openshell_sandbox.yml:264-274`, `secrets.yaml.j2:27-35`).
  - The bridge reads `/etc/sre-agent` (the host config dir mounted there). The sandbox reads `/sandbox/sre-agent` (`render.py:36-37,75-90`) and `/tmp/sre-secrets/*/header`, which `holmes-start.sh:10-15` writes.
  - The `X-API-Key` header matches `HOLMES_API_KEY`: the same secret goes to the pod and to the sandbox's `--env-from`.
- **The install health check does not test the bridge's path (CONFIRMED gap):** `openshell_sandbox.yml:252-261` curls from the host with `--resolve …:127.0.0.1`. It never tests pod → hostAlias → gateway, and never with an API key.
- **Sandbox restart can leave HolmesGPT down (SUSPECTED, high impact):**
  - Config reaches the sandbox only by upload, with no PVC (a test asserts this: `test_collection.py:214`).
  - The upload runs only when the sandbox was recreated (`openshell_sandbox.yml:250`).
  - `holmes-start.sh:9` loops until `.uploaded` exists.
  - If OpenShell restarts the sandbox (`--restart-policy always`) on a fresh filesystem, HolmesGPT never starts, and re-running install does not re-upload because the spec hash is unchanged.
- **Feed posts go through one channel-locked webhook (CONFIRMED in code; server behaviour per Mattermost docs):**
  - Every bridge feed post uses one incoming webhook (`paging.py:32-61`), created with `channel_locked: True` to the critical channel (`chatops.py:113-116`).
  - Handoffs (`channel=ENGINEERING`, `incident.py:163`) and the digest (`channel=DECISIONS`, `health.py:221`) override the channel, which a locked webhook rejects (403).
  - Incident summaries and health posts land in the paging channel.
- **Doc drift (CONFIRMED):** the liveness probe is `/metrics` (`pod.yaml.j2:87`), served by a separate thread, so a stuck tick is never detected. The heartbeat file is written but nothing reads it (`main.py:127-133`).

### 2. Remediation path
**Actuator mode, `signer: actuator`: works end to end in code (CONFIRMED).**
1. The model's `propose_*` call goes through `decide()`: enum target, grounded, alert must justify it, one per run (`proposals.py:91-112`). It lands as a file in the queue.
2. The launchd job (every 60 s) runs `podman exec <pod>-bridge … --proposals-take` (`runner.py:428-440`).
3. `intake → sign_and_post` re-checks the kill switch, ceiling, breaker and rate limit, then signs and posts with the actuator's own bot (`runner.py:255-324`).
4. `engine.cycle → check`: approval read from Mattermost by account ID (bot author, no webhook, unedited, top level, text matches, deny wins), then the kill switch, catalog, breaker, loop check, Alertmanager confirmation and gates (`actuator.py:215-304`, `runner.py:164-204`).
5. `started` is written to the ledger (`actuator.py:473-474`).
6. `ansible-playbook --check` runs, then the real run with `action_container` mapped from the catalog (`executors.py:108-130`).
7. The outcome goes in the card thread (`runner.py:404-415`).
8. A postcondition watch fires if the alert is still firing after the window: audit plus an @channel page, retried (`runner.py:216-245`).

The playbooks are real: restart, verify, rollback (`restart_container.yml`).

Weaknesses:
- `LocalBridge.outcome` ignores the post result and drops the record anyway, so the outcome can be lost silently (`runner.py:409-415`).
- The proposal is signed with `issue=None` (`runner.py:316`): neither the card nor the outcome links back to the incident issue.
- The postcondition only checks that the alert stopped firing, nothing service-level.
- Dry-run never runs `--check` (`actuator.py:470`, `runner.py:335`; roadmap D8 still open).

**Bridge-signer mode is broken in practice (CONFIRMED):**
- HolmesGPT never proposes in this mode: `llm.py:303` only proposes when `proposals_on()`, which means `signer == actuator`. Cards come only from a manual `--actions-propose`.
- Chat setup writes `actuator_chat_token` for a separate bot (`chatops.py:102`), and `runner.chat` prefers it (`runner.py:420-421`).
- The approval check requires `post.user_id == mm.bot_id()`, the actuator bot (`actuator.py:228-235`), but the bridge posts cards as the sre bot. Every bridge card is therefore "not made by the bot account".
- `test_bridge.py:95` hides this: `FakeMM.bot_id()` returns the same BOT that posted.
- Bridge cards also carry no `trigger`, so Alertmanager confirmation is skipped (roadmap D9).

**Flow mode: wired, untested here, with real defects:**
- Intake is the same `podman exec` take/ack; the workflow ID is `action-<qid>` (`worker.py:33-60`). The Action workflow uses the same Runner checks (`action.py`, `activities.py`). CONFIRMED.
- The timeouts don't match (CONFIRMED): `ACTION_TIMEOUT` is 30 min (`action.py:30`), but the executor allows 1800 s for `--check` plus 3600 s for the run (`executors.py:124,129`), and there is no activity heartbeat.
  - A long playbook is recorded `interrupted` while its thread keeps running (sync activity) and later audits `executed`.
  - With `max_workers=1` (`worker.py:74-76`), it also blocks every other workflow's `check` activity, so other cards can expire.
- Checks can race (CONFIRMED structurally): `check` and `execute` are separate activities, so two workflows can both pass rate-limit and breaker checks before either runs. That contradicts the "serial read-check-act" claim (`activities.py:4-6`).
- The `propose` activity retries 20 times (`action.py:35-37,56`). If a post lands but its response is lost, a duplicate card is posted with a new ID.
- After about an hour of chat being down, `outcome` raises an unhandled ActivityError and the workflow fails with the result unposted.
- The Incident workflow (#45) is not built: "this intake is the only way in" (`worker.py:6`).
- `ansible-playbook` is not in the flow venv (`requirements-flow.txt`), so both host jobs depend on whatever is on the launchd PATH (SUSPECTED).

### 3. Production failure modes
- **Alert storms (CONFIRMED):** no grouping; one issue and one investigation per fingerprint. Throughput is 2 runs per 120 s, each up to 900 s, run in sequence inside the tick, against a daily cap of 50.
- **Model or HolmesGPT down (CONFIRMED):** after the first ready check, each failure burns an attempt and the daily cap (`incident.py:296-317`). After 3 attempts in about 30 min the issue says "investigate by hand".
- **GitHub down (CONFIRMED):** an exception in `open` aborts the whole `incidents()` step, investigations included (`incident.py:221-234`).
- **Mattermost down:**
  - The bridge drops notifications without retry, but the GitHub issue stays the record.
  - The actuator re-queues unposted cards, and approval checks "wait".
- **Restart:** state lives on the volume and on host files, and `running` investigations are re-queued. That part is OK. The sandbox restart is the suspected hole above.
- **Single points of failure:** one host, launchd, Podman, one actuator. Its `audit.jsonl` is re-read in full on every check and never rotated.
- **Still open from the roadmap (CONFIRMED by grep):** no caller for `action_counters` (D6) or `reset_breaker` (D7). The guard state can't be reset except by hand-editing `guards.json`.

### 4. Test reality
- **Real end to end:** the eval runner starts an actual HolmesGPT container and drives `proposals.investigate` over real SSE (`eval_runner.py:1-25`). One core case expects a proposal (`core-dependency-recovered-restart.json`). That proves the model plus the propose protocol, but outside OpenShell.
- **Fakes only:**
  - the OpenShell sandbox and gateway path, and bridge → gateway TLS;
  - the Mattermost approval (`ChatServer`/`FakeMM`), Ansible (`FakeIO`), Temporal (time-skipping env, skipped locally);
  - the whole bridge: 7 tests for about 3,000 lines (`test_bridge.py`).
- **Hollow or tautological:**
  - `test_bridge.py:95` uses one bot for both roles and so masks the bridge-signer bug.
  - Many `test_collection.py` tests only grep YAML text (e.g. `:214`, the "sandbox upload" string).
  - Webhook posts are never tested against a channel-locked hook.
  - There is no end-to-end test (roadmap: "PLAN E2").

### 5. Against an "AI SRE" (NeuBird, Resolve)
- **Present:**
  - single-alert RCA with read-only tools: Podman, sandbox logs, Alertmanager, Prometheus;
  - a thin change signal (`deploy_history`);
  - per-alert issues, chat Q&A (`/sre`, DMs);
  - a governed one-target restart.
- **Roadmap only** (`REMEDIATION-ROADMAP.md:225-247, 301-304`):
  - alert grouping and webhook intake;
  - a change timeline, topology or blast radius, incident memory (records can't be queried);
  - log, trace and APM backends; Kubernetes or cloud actions; parameterised actions; undo;
  - Slack and Teams, ITSM, PagerDuty, HA, a UI.
- Remediation is fixed at the APPROVE level (`CEILING_LEVELS`), and only restarts exist.

### Verdict
- **Investigation:** yes, a real but narrow agent. It polls, handles one alert at a time on a single Podman host, and has sound read-only tooling and a real eval gate. Its wiring through the gateway and sandbox is not proven end to end.
- **Remediation:** real in actuator mode, limited to approved restarts with genuine approval verification and at-most-once execution. Bridge-signer mode is dead in practice. Flow mode has correctness bugs and no Incident workflow. Overall it is a governed restart button with an LLM suggesting it, not autonomous remediation.

**Top 5 blockers to real-world use**
1. Sandbox config arrives only by one-time upload with no persistence or re-upload. A sandbox restart probably kills investigations, and the install health check doesn't test the bridge's actual path.
2. Polling-only intake with no grouping or dedup across fingerprints, and throughput of 2 runs per 2 min under a cap of 50 a day. An alert storm means delays and issue spam.
3. Every feed post goes through one channel-locked webhook: handoffs and the digest are rejected, and summaries land in the paging channel. Outcomes aren't linked back to the incident issue.
4. Flow mode: a 30-min activity timeout against a 90-min executor, no heartbeat, a single thread blocking approvals, a check/execute race, and duplicate cards on retry. Bridge-signer mode fails approval outright because the two bots differ.
5. Remediation is restart-only: no parameters, no undo, only an "alert stopped firing" postcondition, no outcome metrics, and no way to reset the breaker. It is a single-host macOS/launchd SPOF with no end-to-end test of the full alert → card → approve → playbook loop.
