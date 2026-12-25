# AGENTS.md — sre-core

Read this before changing anything here. sre-core is the product-agnostic SRE agent core of the Deftfolk
ecosystem; products (Deftfolk itself, Altoguarda, others) consume it by pinning a released image digest.

## The boundary
- **No product facts in the core.** No product names, repositories, hosts, ports, channels or paths in `sre_core/`,
  `templates/`, `skills/`, `rules/` or `evals/`. Product facts come from the product's pack (`sre_core/pack.py`
  schema) or its catalog and plugins. `tests/test_lint.py::test_the_core_names_no_product` enforces it.
- **Standard library only** in `sre_core/` (PyJWT and PyYAML are optional, imported where used). The one exception is
  `sre_core/flow/` (the Temporal orchestration, `docs/BUILD-VS-ADOPT.md` section 7), which may import the pinned
  `temporalio` SDK. Nothing outside `sre_core/flow/` imports it: the approval check, signing, guards, catalog and pack
  code must import and pass their tests without it.
- **A Temporal message is never an approval.** A workflow acts only after an activity re-checks the approval against
  the chat server itself (invariant 1).
- **Secrets never enter the core or a pack.** They are 0600 files in the product's secrets directory.

## The invariants (never weaken them)
1. The agent investigates read-only and proposes; it never executes. Only the actuator runs an action, once,
   after an approver's reaction by account ID on the bot's unedited, top-level, non-webhook card whose text states
   the signed action. A deny wins. The ledger records `started` before acting.
2. Signatures prove integrity, never approval; each product has its own signature domain.
3. A product's catalog is the ceiling; its host configuration only narrows it. Levels above APPROVE need the
   contract's guards for that level first (`CONTRACT.md`; a contract change is a major version).
4. The guards (rate limits, loop breaker, Alertmanager confirmation, postconditions) apply to every action.

## How a change is proven
- `python -m pytest -q` (CI runs it on every push; release.yml publishes only from main after it passes).
- A change to what the model reads (prompts, toolset templates, skills, eval cases) changes the eval gate
  checksum: each product re-runs its eval before it can deploy the new release.
- Keep record compatibility: a 1.0 card must keep its exact signature (`tests/test_guards.py`).

## Releases
Every merge to main builds `ghcr.io/deftfolk/sre-core` (amd64 + arm64) and attests its build provenance.
Products verify it (`gh attestation verify --repo Deftfolk/sre-core --source-ref refs/heads/main`) and pin the
digest through a pull request that their own tests, eval gate and `changed=0` re-run must pass.
