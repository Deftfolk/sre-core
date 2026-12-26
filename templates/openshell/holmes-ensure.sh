#!/bin/sh
# The sandbox command on this gateway stays sleep. A new pod does not start Holmes until this runs.
# Health is checked inside the sandbox. A dead server can leave the listen port owned by the
# runtime, so health times out and a new server cannot bind. One stop and start clears that port.
# Recycle at most once per HOLMES_RECYCLE_SECONDS (default 30 minutes).
set -eu

name=${HOLMES_SANDBOX:-holmesgpt}
cli=${OPENSHELL_CLI:?}
: "${OPENSHELL_WORKSPACE:?}"
: "${OPENSHELL_GATEWAY:?}"
: "${XDG_CONFIG_HOME:?}"
# The file is mounted into the pod. The secret stays out of the deployment command and the logs.
if [ -z "${OPENSHELL_OIDC_CLIENT_SECRET:-}" ] && [ -n "${OPENSHELL_OIDC_CLIENT_SECRET_FILE:-}" ]; then
  OPENSHELL_OIDC_CLIENT_SECRET=$(cat "$OPENSHELL_OIDC_CLIENT_SECRET_FILE")
  export OPENSHELL_OIDC_CLIENT_SECRET
fi
here=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
lifecycle=$here/sandbox-lifecycle.sh
wait_s=${HOLMES_START_WAIT:-12}
recycle_s=${HOLMES_RECYCLE_SECONDS:-1800}
stamp=$XDG_CONFIG_HOME/holmes-last-recycle

flags=
case ${OPENSHELL_GATEWAY_INSECURE:-} in
  1|true|yes|TRUE|YES)
    flags=--gateway-insecure
    export OPENSHELL_GATEWAY_INSECURE=true
    ;;
esac

phase_of() {
  sh "$lifecycle" get "$name" >"$XDG_CONFIG_HOME/holmes-get.out"
  sed -n 's/^[[:space:]]*[Pp]hase:[[:space:]]*\([A-Za-z]*\).*/\1/p' "$XDG_CONFIG_HOME/holmes-get.out" | head -n 1 | tr '[:upper:]' '[:lower:]'
}

wait_ready() {
  i=0
  while [ "$i" -lt 24 ]; do
    phase=$(phase_of || true)
    case $phase in
      ready) return 0 ;;
    esac
    i=$((i + 1))
    sleep 5
  done
  echo "holmes sandbox $name is ${phase:-unreadable}" >&2
  return 1
}

# shellcheck disable=SC2086
healthy() {
  "$cli" sandbox exec "$name" $flags -- /venv/bin/python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:5050/healthz", timeout=3).read()'
}

# shellcheck disable=SC2086
start_server() {
  "$cli" sandbox exec "$name" $flags -- /bin/sh /sandbox/sre-agent/holmes-runtime/start.sh
}

phase=$(phase_of)
case $phase in
  ready) ;;
  stopped|completed|error)
    sh "$lifecycle" start "$name"
    wait_ready
    ;;
  *)
    echo "holmes sandbox $name is ${phase:-unreadable}; leaving it alone"
    exit 0
    ;;
esac

if healthy; then
  echo "holmes healthy"
  exit 0
fi
start_server || true
sleep "$wait_s"
if healthy; then
  echo "holmes started"
  exit 0
fi

now=$(date +%s)
then=0
if [ -f "$stamp" ]; then
  then=$(cat "$stamp" 2>/dev/null || echo 0)
fi
if [ $((now - then)) -lt "$recycle_s" ]; then
  echo "holmes is down; the sandbox was recycled recently" >&2
  exit 1
fi
echo "holmes port is not answering; recycling sandbox $name"
printf '%s\n' "$now" >"$stamp"
sh "$lifecycle" stop "$name"
i=0
while [ "$i" -lt 24 ]; do
  phase=$(phase_of || true)
  case $phase in
    stopped|completed|error) break ;;
  esac
  i=$((i + 1))
  sleep 3
done
sh "$lifecycle" start "$name"
wait_ready
start_server || true
sleep "$wait_s"
healthy
echo "holmes started after a sandbox recycle"
