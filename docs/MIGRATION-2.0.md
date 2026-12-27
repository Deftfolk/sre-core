# Migrating to sre-core 2.0

2.0 changes how HolmesGPT is configured. HolmesGPT now runs as upstream ships it. The pack carries upstream's own
configuration, and the core supplies credentials and network policy instead of choosing tools. `CONTRACT.md`
section 1 changed with it, which makes this a major version.

## What changes for a pack

- **`holmes.builtin_toolsets` is removed.** Move each entry to `holmes.config.toolsets` and add `"enabled": true`:
  `{"grafana/loki": {"config": {...}}}` becomes `{"grafana/loki": {"enabled": true, "config": {...}}}`.
- **`sandbox.extra_endpoints` is removed.** Each entry becomes a `sandbox.egress` entry:
  `{"host": "h", "port": 1, "methods": ["GET"]}` becomes `{"host": "h", "port": 1, "rules": [{"method": "GET",
  "path": "/**"}]}`.
- **Upstream's default toolsets are on.** The core no longer sets `ENABLED_BY_DEFAULT_TOOLSETS=""` or switches
  built-ins off. A toolset whose backend the sandbox cannot reach stays unavailable. Only `bash` is always off.
- **Any upstream setting can go in `holmes.config`**: toolsets, `mcp_servers`, `max_steps` and others. The core
  refuses only `model`, `custom_toolsets` and `custom_skill_paths`, which it sets from the pack.
- **A credential anywhere in `holmes.config`** is written as `"{{ env.SRE_TOOLSET_<NAME> }}"`. If the core does not
  know the host that reads it, add a `sandbox.egress` entry with that `credential`. Validation names any credential
  that has nowhere to go.

## What the install does on the next run

The rendered HolmesGPT config and the sandbox policy change, so the eval gate's checksum changes: re-run the eval,
then the install. The HolmesGPT sandbox is recreated once with the new config.

See the README, "A product pack", for the fields and what the sandbox enforces.
