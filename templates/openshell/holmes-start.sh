# sre-core: the HolmesGPT sandbox's start command (OpenShell runs it with sh -c). The core uploads the rendered config
# and skills to /sandbox/sre-agent after the sandbox starts (openshell sandbox upload; no host mounts, the same on any
# gateway) and the marker file last; HolmesGPT starts once the marker is there. The toolsets read their auth headers
# from /tmp/sre-secrets/<source>/header: written here with the OpenShell placeholders the providers put in the
# environment (the supervisor swaps in the real token only on the endpoints the provider profile allows).
set -eu
umask 077
C=/sandbox/sre-agent
i=0
until [ -f "$C/.uploaded" ]; do                    # no config after 10 min: exit, so the restart loop shows it
  i=$((i + 1)); [ "$i" -le 300 ] || { echo "no config uploaded to $C after 10 min: re-run the install" >&2; exit 1; }
  sleep 2
done
S=/tmp/sre-secrets
mkdir -p "$S/observer" /tmp/.holmes
printf 'Authorization: Bearer %s' "$OBSERVER_TOKEN" > "$S/observer/header"
if [ -n "${ALERTMANAGER_BASIC:-}" ]; then          # only when the pack's Alertmanager needs auth (a placeholder too)
  mkdir -p "$S/alertmanager"; printf 'Authorization: Basic %s' "$ALERTMANAGER_BASIC" > "$S/alertmanager/header"
fi
cp "$C/holmes/config.yaml" /tmp/.holmes/config.yaml
cd /app
exec python -u server.py
