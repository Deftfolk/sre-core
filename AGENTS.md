# AGENTS.md — sre-core

Read this before changing anything here. sre-core is the product-agnostic integration around HolmesGPT for the
Deftfolk ecosystem; products (Deftfolk itself, Altoguarda, others) consume it by pinning a released image digest.
Since 3.0, HolmesGPT is the agent as upstream ships it: it investigates and remediates with its own tools. sre-core
only integrates what upstream does not cover: Mattermost (conversations, paging, the approval cards), the
Alertmanager-to-HolmesGPT loop, the Podman and OpenShell observer views, and the install.

## The boundary
- **No product facts in the core.** No product names, repositories, hosts, ports, channels or paths in `sre_core/`,
  `templates/`, `skills/`, `rules/` or `evals/`. Product facts come from the product's pack (`sre_core/pack.py`
  schema) and its observer plugin. `tests/test_lint.py::test_the_core_names_no_product` enforces it.
- **Standard library only** in `sre_core/` (PyJWT and PyYAML are optional, imported where used).
- **Do not rebuild what HolmesGPT has.** Toolsets, MCP servers, remediation tools and their approval are upstream's,
  configured through the pack's `holmes.config`. The core supplies credentials (OpenShell placeholders) and the
  sandbox's network policy; it does not choose tools.
- **Secrets never enter the core or a pack.** They are 0600 files in the product's secrets directory.

## The invariants (never weaken them)
1. **Every write HolmesGPT makes waits for a human.** HolmesGPT runs with upstream tool approval on; a write pauses
   until the bridge answers. The bridge approves only after an approver's reaction, by account ID, on its own bot's
   unedited, top-level, non-webhook card in the decisions channel, re-read from the chat server itself. A deny wins.
   Each pause is answered once.
2. **The kill switch refuses every write**, before the card is posted and again when the decision is read.
3. **No bash toolset**, and HolmesGPT always runs in its OpenShell sandbox with placeholder credentials and
   deny-by-default egress.
4. **The remediation tool's scope is the ceiling.** Its ServiceAccount, RBAC and allow-lists bound what any
   approval can do (`CONTRACT.md`; a contract change is a major version).

## How a change is proven
- `python -m pytest -q` (CI runs it on every push; release.yml publishes only from main after it passes).
- A change to what the model reads (prompts, rendered toolsets and config, skills, eval cases) changes the eval
  gate checksum: each product re-runs its eval before it can deploy the new release.

## Releases
Every merge to main builds `ghcr.io/deftfolk/sre-core` (amd64 + arm64) and attests its build provenance.
Products verify it (`gh attestation verify --repo Deftfolk/sre-core --source-ref refs/heads/main`) and pin the
digest through a pull request that their own tests, eval gate and `changed=0` re-run must pass.
