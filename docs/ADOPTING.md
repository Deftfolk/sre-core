# Adopting sre-core (a product starting fresh)

This is the path for a product that does not run sre-core yet. A product that runs an earlier sre-core release
follows the migration guides instead (`docs/MIGRATION-*.md`).

## What you get, and what you do not

- **Investigation** of every alert you route to it (or the ones `routing.alert_selector` matches), by upstream
  HolmesGPT in an OpenShell sandbox, with upstream's toolsets and the skills you give it. The answer goes to your
  chat and to an incident record (GitHub issues, or local issues when GitHub is off).
- **Remediation only where an upstream remediation tool exists.** On Kubernetes and OpenShift that is upstream's
  Kubernetes Remediation MCP server: HolmesGPT pauses before each write and the bridge answers only after an
  approver's reaction on a card in Mattermost (README, "How a write is approved"). **On Podman the agent investigates
  and recommends; a human runs the fix.**
- sre-core does not choose HolmesGPT's tools. You configure them in `holmes.config` as upstream writes them; sre-core
  supplies credentials (OpenShell placeholders) and the sandbox's network policy.
- The only guard is the kill switch. There is no actuator, action catalog or automatic action.

## Choose a target

| | Podman (`install.target: podman`, the default) | OpenShift (`install.target: openshift`) |
|---|---|---|
| Runs | one pod: bridge, observer, bundled Prometheus and Alertmanager (or yours) | Deployments in a namespace |
| OpenShell gateway | sre-core provisions one (`mode: bundled`) or uses yours (`mode: external`) | the cluster's existing gateway |
| Investigates with | the observer's Podman views and Prometheus | upstream `kubernetes/*` and `prometheus/metrics`, both Alertmanagers |
| Remediates | no | upstream's remediation server (`integrations.remediation.enabled`) |
| Tested live | macOS, rootful Podman machine, investigation (README) | OpenShift 4.20 with Red Hat OpenShift AI's gateway, including an approved write (README) |

## 1. Write the pack

Start from a pack that ran:

- OpenShift: [`examples/openshift`](../examples/openshift) (its README lists what to replace).
- Podman: [`tests/fixtures/deftfolk-v2`](../tests/fixtures/deftfolk-v2), a complete Podman pack used by the tests.

Then set your own: `id`, `namespace` (label prefix, state root, metric prefix), `install`, `integrations` (ports or
URLs; on OpenShift both Alertmanagers via `integrations.alertmanager.also`), `mattermost` (team, channels),
`people` (owners, approvers), `routing`, `observer` (the pods or namespaces it may read), `holmes` (model list,
`holmes.config`, toolsets) and `paths` (your skills, rules, eval cases). Product-specific skills and alert rules live
in the pack; the core's generic skills and rules come with sre-core.

Check it:

```bash
python -m sre_core.conformance /path/to/pack.json     # schema, plugins, rendering, lint, eval cases
```

## 2. The secrets directory

0600 files, never in git. The install generates `holmes_api_key`, `holmes_approval_key` and `observer_token` when they
are missing. You provide:

- `model.env`: `OPENAI_API_BASE`, `OPENAI_API_KEY` and, when your model list reads it, `SRE_MODEL`;
- `ids.json`: `{"approver_ids": [...], "decisions_channel_id": "..."}` (Mattermost account and channel IDs);
- `sre_chat_token`: the agent bot's Mattermost token (without it, chat features stay off);
- optional: `critical_webhook_url` (critical pages), `slash_token` (`/sre`);
- OpenShift: `openshell_oidc_client_secret` (the gateway's OIDC client); `ca_file` is built from the cluster when absent;
- any credential your `holmes.config` names as `{{ env.SRE_TOOLSET_<NAME> }}` or `holmes.secret_env`.

The chat side (channels, the bot, its token, `ids.json`) can be created by `sre_core.chatops.setup()`, called from
your own wrapper, or by hand.

## 3. Run the eval

A change to what the model reads changes the eval gate's checksum, and the install refuses to deploy until the eval
passes your threshold (never below 80%):

```bash
python -m sre_core.evals run /path/to/pack.json --image <HolmesGPT image> --model-env /path/to/secrets/model.env \
  --key-file /path/to/eval.key        # writes <state_root>/sre/eval/last.json, which the install's gate reads
```

Write each case from a real incident: the alert, the observer's views, the series Prometheus held
(`fixtures.prometheus`, backfilled into a temporary pinned Prometheus, so HolmesGPT's PromQL is answered for real) and
the product routes your toolsets read (fixtures named after the route, `/v1/a/b` → `a__b`). The README's "The eval
gate" lists exactly what the eval exercises. Running it needs Podman (HolmesGPT and the temporary Prometheus are
containers).

## 4. Install and verify

Pin sre-core by digest and verify its provenance:

```bash
gh attestation verify oci://ghcr.io/deftfolk/sre-core@sha256:<digest> --repo Deftfolk/sre-core --source-ref refs/heads/main
export ANSIBLE_COLLECTIONS_PATH=/path/to/sre-core
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/install.yml -e '{"sre_pack_file": "...",
  "sre_secrets_dir": "...", "sre_core_dir": "/path/to/sre-core", "sre_image": "ghcr.io/deftfolk/sre-core@sha256:<digest>"}'
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/test.yml -e '{...the same...}'
```

On OpenShift use `install_openshift.yml` and `test_openshift.yml`; on the k3s cluster in Podman Desktop (`install.target: kubernetes`) use `install_kubernetes.yml` and `test_kubernetes.yml`. `--check` plans a change without making it. On
a host never installed, the plan validates the pack, reads the eval gate and renders the config, then ends with
"first install" (the later steps read secrets and config that only a real run creates). A re-run with the same
inputs reports `changed=0`; `down.yml` / `down_openshift.yml` stop the agent and keep its data. A product plugin that reads host
state on Podman passes `sre_observer_mounts` (read-only directories) and `sre_extra_env`.

## Things that bit earlier adopters

- On Podman, keep the pack's host ports distinct (validation refuses collisions; the bundled gateway's API defaults to
  the gateway port + 1).
- On OpenShift, the gateway's CLI must match its version (`integrations.openshell.cli_version`); enable upstream's
  Kubernetes toolsets in `holmes.config.toolsets`; turn `internet` off when the sandbox has no internet egress.
- A test install next to a live one needs its own `integrations.openshell.workspace` (providers are per workspace)
  and `settings.conversations: 0` when it shares a chat bot.
- An alert storm is worked concurrently (`settings.max_parallel_investigations`), critical first.
- Behaviour your old bridge had through environment variables is now in the pack: free channels, direct messages,
  the conversation epoch, the digest, the paging mode and where non-critical investigations are shown (README,
  "Chat, paging, GitHub issues and liveness"). Check each one; the defaults are digest on, paging `off-host`, and
  every investigation shown in the critical channel.
- GitHub issues are on unless `integrations.github.enabled` is false; then the install needs `github_app_id`,
  `github_installation_id` and `github_app.pem` in the secrets directory.

See the README for the details behind each step, `CONTRACT.md` for the roles and the approval rule, and
`docs/TOPOLOGY.md` for hardening.
