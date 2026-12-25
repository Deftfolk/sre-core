> Independent adversarial security audit, 2026-12-25 (main @ 3bfe1ce). Findings were reproduced in code before acting.
> Fixed: 1, 2, 3, 5 and the playbook-quoting half of 7 (1c5b3c6); 6 is now stated in CONTRACT.md. Open: 4, the hash
> half of 7, and the suspected items. The "uncommitted edits by someone else" the auditor saw were the workspace fix
> in progress (babccc0).

# Adversarial security audit of sre-core

## Confirmed (traced in code)

1. **HIGH: the Temporal `execute` activity trusted its input, and Temporal has no authentication.**
   - `run_approved()` checked only the kill switch and dry-run mode. It didn't check the signature, the approval, the
     expiry, the catalog, the rate limits, or whether the proposal ID had already run. `flow/activities.py` called it
     with whatever proposal the workflow passed.
   - The Temporal frontend binds 0.0.0.0, with no TLS or authorization, in the same pod as the bridge.
   - **Attack:** with code execution in the bridge, start a workflow on `sre-actuator-<pack id>` that schedules
     `execute` with a forged proposal. The real worker runs the executor, with no card and no approval.
   - **Second route:** a `temporal workflow reset` re-runs a finished action, which breaks at-most-once.
   - **Escalation:** a forged target that isn't in the catalog falls back to `action_container = target`.
     `restart_host_job.yml` used `"gui/$(id -u)/{{ action_container | quote }}"`, where `$(...)` still runs inside the
     double quotes.
   - **Fixed:** `Runner.run_if_approved` re-runs the whole check right before acting, refuses a proposal the audit log
     shows already ran, and the playbook validates and quotes the label correctly.
2. **MEDIUM: on the cron path, an approval never expired once given.** It stayed valid while a gate held the action.
   **Fixed:** it ends with the card's lifetime.
3. **MEDIUM: rate limits could be raced on the Temporal path** (`check` and `execute` were separate activities).
   **Fixed:** check and act now happen in one serial activity.
4. **LOW-MEDIUM: the two-person rule never applies in practice.** Both signers set `requested_by = host-cli`, which
   is exempt. The real requester is stored only as the unsigned `origin`. **Open.**
5. **LOW: the bridge controlled workflow input** (for example `action_timeout_s`). **Fixed:** only proposal fields
   pass.
6. **LOW: a real credential is in the sandbox** (`HOLMES_API_KEY` via `--env-from`). It's the key HolmesGPT's own API
   checks. **Now stated in CONTRACT.md.**
7. **LOW (hardening):**
   - the `quote`-inside-double-quotes bug: **fixed**;
   - an unsalted `sha256(creds_json)` is kept in the provider state, so a low-entropy password could be brute-forced
     from it: **open**.

## Suspected

- **Unquoted parameters in `templates/holmes/toolsets/core.yaml`** (`{{ container }}`, `{{ tail }}`,
  `{{ since }}`). These are safe only if HolmesGPT shell-escapes tool parameters. If it doesn't, a prompt-injected
  argument gets a shell in the sandbox. Egress stays limited by the policy.
- **Broad `GET /**` egress on built-in toolsets.** Grafana's datasource proxy and Datadog endpoints are reachable
  within the credential's role.
- **No tests** checked a forged or unapproved `execute`, or that an approval expires. Both now exist.

## Checked and held up

- **The approval check:** per-product and per-record HMAC domains; bot author; not a webhook; top-level;
  decisions channel; unedited and not deleted; proposal prop; card text equals the signed action; reactions only
  by approver account ID and after the card's creation; deny wins.
- **Separate identities:** separate bridge and actuator bot tokens, and with `signer: actuator` the bridge has no
  HMAC key.
- **The cron ledger:** `started` is written before acting, `interrupted` never re-runs, and an unreadable ledger stops
  the cycle.
- **Kill switch and catalog:** the kill switch is checked at three points, and the catalog ceiling is APPROVE only.
- **The proposal path:** frontend-tool arguments are whitelisted; text is cleaned; one proposal per investigation,
  and only after a tool call succeeded; dedup by queue ID; Alertmanager confirmation by fingerprint.
- **Packs and rendering:** plugin and pack paths are confined; `SAFE_VALUE`; read-only GraphQL.
- **Install and observer:** credentials go through the environment, not the command line; `no_log` on the secret
  tasks; the observer is on loopback with a constant-time token check; state files are 0600.
