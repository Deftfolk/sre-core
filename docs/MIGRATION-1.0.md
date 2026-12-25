# Migrating a product to sre-core 1.0 (OpenShell is mandatory)

sre-core 1.0 always runs HolmesGPT in an OpenShell sandbox, on a gateway the core provisions for each product
(docs/BUILD-VS-ADOPT.md decision 10; CONTRACT.md section 1). A pack that still says `holmes.placement: pod`, or that
names no bundled OpenShell gateway, is refused when it loads, with a pointer to this page.

## What changes in the pack

```json
"holmes": {"placement": "sandbox", ...},
"integrations": {
  "openshell": {"mode": "bundled", "gateway_port": 19870}
}
```

- **`gateway_port`:** a free port on the host's loopback. The gateway is published there and nowhere else.
- **`host_gateway_ip` (optional):** the host as sandboxes reach it. The default, `192.168.127.254`, is the Podman
  machine's gvproxy address on macOS. Set it for another runtime.
- **`integrations.openshell.cli`:** remove it. The core installs the pinned CLI at `<state_root>/sre/openshell/os`.
  The observer and the actuator use it there.
- **`holmes.builtin_toolsets`:** these keep working. Each needs an `api_url` (Datadog and New Relic have defaults),
  and credentials can be an API key or token only. Basic auth and custom header maps are refused in the sandbox for
  now.
- **Alertmanager with `auth: true`:** this keeps working. The credential becomes a provider placeholder.

## What the install does on the next run

1. Plays one privileged k3s pod per product (`<install.pod>-openshell`), on its own network and volume. It also
   lays down the Agent Sandbox controller and the signed OpenShell chart, and installs the pinned CLI.
2. Imports the provider profiles and creates the providers: the model key from `model.env`, the observer token, and
   any toolset and Alertmanager credentials. The sandbox only ever sees placeholders.
3. Creates the `holmesgpt` sandbox from the pinned upstream HolmesGPT image, with the rendered policy and read-only
   config and history. It is exposed through the gateway with bearer passthrough.
4. Recreates the agent pod without its `holmes` container. The bridge reaches HolmesGPT through the gateway, using the
   gateway's CA.

## Before upgrading

- **Host resources:** allow about 1.5 GB of RAM and a few GB of disk for k3s and the images. The sandbox itself takes
  up to 2 CPU and 2 GiB.
- **The eval:** re-run it on the release. The rendered config and policy change, so the gate checksum moves.
- **Rollback:** pin the previous release. A 1.0 install leaves the agent data volume untouched. To remove the
  platform, remove the `<install.pod>-openshell` pod and its `-openshell` volume.
