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
# Real credentials for hosts the supervisor cannot inspect (holmes.secret_env; a private-CA HTTPS host reached through a
# `tls: passthrough` egress entry): the CAs the install uploaded join the sandbox's own bundle, so inspected hosts
# keep working, and HolmesGPT verifies those hosts itself.
if [ -d "$C/trust" ] && [ -n "$(ls -A "$C/trust" 2>/dev/null)" ]; then
  B=/tmp/sre-ca-bundle.pem
  for f in "${SSL_CERT_FILE:-/etc/ssl/certs/ca-certificates.crt}" "$C"/trust/*; do
    cat "$f"; echo                               # one newline between files: a PEM file without one breaks the bundle
  done > "$B"
  export SSL_CERT_FILE="$B" REQUESTS_CA_BUNDLE="$B" CURL_CA_BUNDLE="$B"
fi
indirect() {                                     # the value of the variable named $1 (an SRE_SECRET_* name)
  case "$1" in SRE_SECRET_[A-Z0-9_]*) eval "printf '%s' \"\${$1:-}\"" ;; *) return 1 ;; esac
}
if [ -n "${SRE_KUBE_SERVER:-}" ] && [ -n "${SRE_KUBE_TOKEN_ENV:-}" ]; then   # upstream kubernetes/* toolsets
  mkdir -p /tmp/.kube
  cat > /tmp/.kube/config <<KUBE
apiVersion: v1
kind: Config
clusters: [{name: cluster, cluster: {server: "$SRE_KUBE_SERVER", certificate-authority: "${SSL_CERT_FILE:-}"}}]
users: [{name: holmes, user: {token: "$(indirect "$SRE_KUBE_TOKEN_ENV")"}}]
contexts: [{name: holmes, context: {cluster: cluster, user: holmes}}]
current-context: holmes
KUBE
  export KUBECONFIG=/tmp/.kube/config
fi
if [ -n "${SRE_ALERTMANAGER_TOKEN_ENV:-}" ]; then  # a bearer token Alertmanager checks (integrations.alertmanager.token_env)
  mkdir -p "$S/alertmanager"; printf 'Authorization: Bearer %s' "$(indirect "$SRE_ALERTMANAGER_TOKEN_ENV")" > "$S/alertmanager/header"
fi
cp "$C/holmes/config.yaml" /tmp/.holmes/config.yaml
cd /app
exec python -u server.py
