# Reference pack: a general OpenShift SRE agent

`pack.json` here is the configuration that ran live on an OpenShift 4.20 cluster on 2026-12-27 (see the main
README, "OpenShift"), with the cluster's hostnames replaced by `apps.cluster.example.com`. One agent for any issue on
the cluster: every warning or critical alert from the platform Alertmanager (`alertmanager-main`) and the
user-workload Alertmanager, HolmesGPT in the cluster's existing OpenShell gateway, and upstream's Kubernetes
Remediation MCP server with every write approved on a card in Mattermost. OpenShell is monitored too
(`integrations.openshell.monitor`).

## Replace before installing

- every `apps.cluster.example.com` (the OpenShell gateway route and the OIDC issuer) with your cluster's apps domain;
- `integrations.chat.url` with your Mattermost Service, and `mattermost.team` / `mattermost.channels` with yours;
- `install.namespace` (it must exist, or set `install.create_namespace`) and `integrations.observer.url` to match it;
- `integrations.openshell`: the gateway's `workspace`, `service` (namespace, name, port, labels),
  `oidc.client_id` / `oidc.audience`, and `cli_version` = the gateway's OpenShell version;
- `observer.platform`: the namespaces, sandboxes and Deployments of your OpenShell install;
- `model_list.yaml`: your model.

## The secrets directory (0600 files, never in git)

- `model.env`: `OPENAI_API_BASE`, `OPENAI_API_KEY`, `SRE_MODEL`;
- `ids.json`: `{"approver_ids": [...], "decisions_channel_id": "..."}` (Mattermost account and channel IDs);
- `sre_chat_token`: the agent bot's Mattermost token;
- `openshell_oidc_client_secret`: the gateway's OIDC client secret;
- `openshell-ca.crt`: optional; when missing, the install builds it from the cluster (the gateway's CA and the
  ingress CA).

## Install

```bash
export ANSIBLE_COLLECTIONS_PATH=/path/to/sre-core
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/install_openshift.yml -e '{
  "sre_pack_file": "/path/to/pack.json", "sre_secrets_dir": "/path/to/secrets",
  "sre_core_dir": "/path/to/sre-core", "sre_image": "<sre-core image by digest>"}'
ansible-playbook ansible_collections/deftfolk/sre_core/playbooks/test_openshift.yml -e '{...the same...}'
```

The cluster must be able to pull `sre_image`; on the tested cluster the image was pushed to its internal registry.
