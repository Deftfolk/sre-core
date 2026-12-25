# sre-core: the HolmesGPT sandbox's start command (OpenShell runs it with sh -c). The toolsets read their auth headers
# from /tmp/sre-secrets/<source>/header: written here with the OpenShell placeholders the providers put in the
# environment (the supervisor swaps in the real token only on the endpoints the provider profile allows). The
# rendered config is read-only at /etc/sre-agent; HolmesGPT gets a private copy of config.yaml in /tmp.
set -eu
umask 077
S=/tmp/sre-secrets
mkdir -p "$S/observer" /tmp/.holmes
printf 'Authorization: Bearer %s' "$OBSERVER_TOKEN" > "$S/observer/header"
if [ -n "${ALERTMANAGER_BASIC:-}" ]; then          # only when the pack's Alertmanager needs auth (a placeholder too)
  mkdir -p "$S/alertmanager"; printf 'Authorization: Basic %s' "$ALERTMANAGER_BASIC" > "$S/alertmanager/header"
fi
cp /etc/sre-agent/holmes/config.yaml /tmp/.holmes/config.yaml
cd /app
exec python -u server.py
