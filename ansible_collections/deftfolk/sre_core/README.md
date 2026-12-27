# deftfolk.sre_core

Install a product's SRE agent from its product pack (docs/PLAN.md D2). Idempotent: a re-run reports `changed=0`.

    ansible-playbook deftfolk.sre_core.install -e sre_pack_file=/path/to/sre-pack/pack.json \
      -e sre_secrets_dir=~/.myproduct/sre/secrets -e sre_image=ghcr.io/deftfolk/sre-core@sha256:... \
      -e sre_core_dir=/path/to/extracted/sre-core

Roles: `install` (secrets, render, eval gate, the observer host job, the agent's pod and HolmesGPT's sandbox),
`down` (stops the pod and host jobs, keeps the data volume and secrets), `test` (health of every part).
