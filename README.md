# sre-core

The product-agnostic core of an agentic SRE: a HolmesGPT-based agent that investigates incidents on its own and
changes a system only through signed, single-use actions an owner approves in chat.

sre-core holds nothing about any one product. A product becomes SRE-managed by writing a **product pack** —
its facts (namespaces, chat team and channels, alert routing, schedule, observer scope, endpoints), its action
catalog, and plugins for actions only it has — and reuses the core's engine and integrations instead of
rewriting them.

Part of the [Deftfolk](https://github.com/Deftfolk) ecosystem. Deftfolk's own SRE agent is the reference
product; its pack is the test pack here.

## What is in the core

| Module | What it does |
|---|---|
| `sre_core.pack` | Loads a product pack (`sre-pack/v1`, JSON) and refuses an invalid one as a whole, listing every problem. Read-only result. |
| `sre_core.cards` | Guarded-action records: proposals and decisions, HMAC signatures with a per-product domain (`<pack id>-action-proposal-v1`), id/time/requester rules, the two-person rule, a `Catalog` of a product's actions, and reusable validators (restart a workload, a fixed control parameter, re-pin image digests). |
| `sre_core.actuator` | The executor engine: a ledger that records `started` before acting (every approval runs at most once; an unreadable ledger stops), an append-only audit log, a run lock, outcomes queued back to the chat bridge, the approval read from the chat server itself, the cycle, bounded subprocess helpers and a generic workload-restart executor. |
| `sre_core.evals` | The eval gate: frozen incidents replayed against HolmesGPT (`python -m sre_core.evals run PACK.json --image IMAGE@sha256:... --model-env model.env --key-file eval.key`: the observer in fixtures mode, a temporary hardened HolmesGPT container, the bridge's own prompts and proposal loop), graded, a majority of runs, an HMAC-signed result bound to the gate checksum, the model and the image; `verify` exits 3 on a tampered result. |
| `CONTRACT.md` | The SRE agent contract every product carries unchanged: autonomy levels, roles, guards. |

Standard library only, Python 3.11+.

## The rules the core enforces

- The agent proposes; it never executes. An action runs only after an approver's reaction, by account ID, on the
  bot's own unedited, top-level card that is not a webhook post and whose text states the signed action. A deny
  wins. Each approval runs at most once.
- Signatures prove integrity (what was proposed is what runs), never approval. Products never cross-verify.
- A product's ceilings live in its catalog (reviewed code); its host configuration can only narrow them.
- Secrets never enter the core or a pack; they stay in the product's own vault.

## A product pack

```
pack.json        identity, namespaces, chat names, routing, schedule, paging, observer scope, integrations
catalog          the product's actions built with sre_core.cards (validators, card lines, approve reactions)
plugins          executors and gates only that product has
skills/ evals/ rules/ toolsets/ policies/
```

See `tests/fixtures/deftfolk-pack.json` and the catalog in `tests/test_core.py`.

## Status

0.1.0: extracted from a production deployment, where it runs live behind an approval ledger, and checked against
Deftfolk's SRE agent. Next: one record schema across products (`level`, `trigger`), the contract's guard engine
(rate limits, loop breaker, alert confirmation, postconditions), actuator-only signing, the bridge loop and
integrations (Mattermost, GitHub, Alertmanager, Prometheus, HolmesGPT, OpenShell), templated toolsets and
sandbox policies, generic skills, and a signed, attested image that products pin by digest.

## Develop

```bash
python -m pip install pytest
python -m pytest -q
```

MIT licensed.
