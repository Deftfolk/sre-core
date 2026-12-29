# sre-core 3.1: OpenShift, settings, real credentials for private-CA hosts

3.1 adds; it removes nothing. A 3.0 pack keeps working unchanged (its `install.target` is `podman`).

## The OpenShift install (`install.target: openshift`)

- **Pack fields.** `install: {target: openshift, namespace, secret_prefix, create_namespace?, storage_size?,
  storage_class?, resources?}`. `integrations.observer.url` is the observer's Service as the sandbox reaches it.
  `integrations.openshell` is the cluster's gateway: `{mode: external, endpoint, gateway, workspace?, service:
  {namespace, name, port}, oidc: {issuer, client_id, audience?, secret_file}, ca_file, insecure?,
  supervisor_labels?}`; the two files are in the secrets directory.
- **Playbooks.** `install_openshift.yml`, `test_openshift.yml`, `down_openshift.yml` (the plain `install.yml` and its
  siblings choose the target from the pack too). The install needs `oc` logged in and `helm`.
- **What it creates.** The bridge and the observer (Deployments, RBAC, the pack as a ConfigMap, a data volume,
  Services); a read-only ServiceAccount for HolmesGPT bound to upstream's Holmes ClusterRole (from upstream's chart,
  without a `secrets` rule), `cluster-monitoring-view` and Alertmanager's read API; HolmesGPT's sandbox on the
  cluster's gateway. It writes `holmes-reader-token`, `cluster-ca.crt` and `service-ca.crt` to the secrets directory.
- **Remediation.** `integrations.remediation: {enabled, namespace?, release?, namespaces?}` deploys upstream's
  Kubernetes Remediation MCP server from upstream's chart (pinned in `images.json` as `holmes_chart`), fixed for
  OpenShift, and wires it into HolmesGPT's config. `namespaces` narrows its ClusterRole to one Role per namespace.
  Not on a Podman product.
- **Kill switch.** A ConfigMap `<secret_prefix>-kill-switch` with a key `disabled` (the bridge reads it as the
  `disabled` file).

## Real credentials for hosts the sandbox cannot inspect

OpenShell places a credential only on a connection it inspects, and it cannot inspect an HTTPS host signed by a
private CA (a cluster's API server, Thanos, Alertmanager). For those hosts HolmesGPT holds the real read-only value:

- `holmes.secret_env: {SRE_SECRET_<NAME>: file}`: secret env in the sandbox, referenced in `holmes.config` as
  `"{{ env.SRE_SECRET_<NAME> }}"` (alone or after an auth scheme, as upstream's toolsets take it).
- `holmes.trust: [file]`: CAs uploaded into the sandbox and added to its bundle (the sandbox's own CA stays first).
- `holmes.kubeconfig: {server, token_env}`: the start script writes a kubeconfig for upstream's `kubernetes/*`.
- `integrations.alertmanager.token_env`: the core's Alertmanager tool sends that bearer token.
- `sandbox.egress` entries for those hosts take `tls: passthrough` (a raw tunnel; no credential, no rules) and an
  optional `allowed_ips`. Use the host's full name: the sandbox matches by the name the client uses.

## Settings

`settings` holds the bridge's operating values (loop interval, runs per tick, retries, record retention, timeouts,
conversation limits, write rounds); every field is optional and keeps its 3.0 value by default
(`sre_core.pack.SETTINGS`). The old environment variables still override.

## Optional

- `holmes.otel: {endpoint, protocol?, service_name?}`: upstream's OpenTelemetry export, with an egress entry.
- `holmes.sandbox: {name?, cpu?, memory?}`: the sandbox's name and size (OpenShift default 500m and 1Gi).
- `integrations.openshell.workspace`: the OpenShell workspace (default `sre`).

## 3.2

- `routing.alert_selector`: Alertmanager matchers (`label="v"`, `label=~"a|b"`, `!=`, `!~`) the bridge passes to
  Alertmanager's own filter; an alert must match all of them. It replaces `ALERTMANAGER_ALERTNAME`, which still works.
- `integrations.openshell.monitor: true` and `integrations.openshell.service.labels`: the OpenShell ServiceMonitors and
  alert rules (README, OpenShift install).
- `integrations.openshell.ca_secret`: the gateway TLS Secret the install reads the CA from when `ca_file` is missing.
- Skills `openshell-relay` and `openshell-storage` are new; `openshell-platform`, `agent-sandbox` and
  `sandbox-remediation` now use upstream's `kubernetes/*` tools and `run_kubectl_command`.

- **`integrations.alertmanager.also`** (3.2): more Alertmanager URLs the bridge reads, merged by fingerprint. On
  OpenShift, list the platform Alertmanager (`alertmanager-main` in `openshift-monitoring`, port 9094) next to the
  user-workload one; the bridge's ServiceAccount needs read access to both.

## 3.3

- **Podman: every part is a container.** The observer moved from a launchd job into the agent's pod; an upgrade
  removes the old job. It reads the product's containers through the Podman socket (mounted read-only into it
  alone) and the OpenShell gateway's sandboxes through the gateway's Kubernetes API. With a bundled gateway the
  install publishes k3s's API on host loopback (`integrations.openshell.api_port`, default the gateway port + 1;
  the k3s pod is recreated once to add it) and creates a read-only ServiceAccount; an existing gateway needs
  `integrations.openshell.kube_url` and the files `openshell_kube_token`, `openshell_kube_ca.crt`.
- **Without launchd** (a container, a cluster) nothing about launchd host jobs is reported: not applicable, not down.
- Also on main since 3.2: concurrent investigations (`settings.max_parallel_investigations`), critical alerts
  first, and alert windows by severity (`settings.alert_for_minutes_*`).
