#!/bin/sh
# Gateway lifecycle for one sandbox: get, start, or stop.
#
# The sandbox controller creates the workload pod from the Sandbox object.
# This script talks to the gateway, which creates the supervisor and the bootstrap
# secret and then lets that controller schedule the pod. Applying spec.operatingMode
# is not a start and is not a stop.
#
# Required env: OPENSHELL_CLI, OPENSHELL_WORKSPACE, OPENSHELL_GATEWAY, XDG_CONFIG_HOME.
# First registration also needs OPENSHELL_GATEWAY_ENDPOINT, OPENSHELL_OIDC_ISSUER,
# OPENSHELL_OIDC_CLIENT_ID, and OPENSHELL_OIDC_CLIENT_SECRET. Optional:
# OPENSHELL_OIDC_AUDIENCE, OPENSHELL_GATEWAY_INSECURE=1.
# Exit 0 done, 3 the phase does not allow this verb, anything else a gateway failure.
set -eu

cmd=${1:?get, start, or stop}
name=${2:?sandbox name}
cli=${OPENSHELL_CLI:?}
gateway=${OPENSHELL_GATEWAY:?}
: "${OPENSHELL_WORKSPACE:?}"
: "${XDG_CONFIG_HOME:?}"

flags=
case ${OPENSHELL_GATEWAY_INSECURE:-} in
  1|true|yes|TRUE|YES)
    flags=--gateway-insecure
    # The CLI reads this variable as the flag value and accepts only true or false.
    export OPENSHELL_GATEWAY_INSECURE=true
    ;;
  *) unset OPENSHELL_GATEWAY_INSECURE ;;
esac

refuse() {
  echo "$1" >&2
  exit 3
}

meta=$XDG_CONFIG_HOME/openshell/gateways/$gateway/metadata.json
err=$XDG_CONFIG_HOME/sandbox-get.err
mkdir -p "$XDG_CONFIG_HOME"

gateway_add() {
  : "${OPENSHELL_GATEWAY_ENDPOINT:?}"
  : "${OPENSHELL_OIDC_ISSUER:?}"
  : "${OPENSHELL_OIDC_CLIENT_ID:?}"
  : "${OPENSHELL_OIDC_CLIENT_SECRET:?}"
  set -- "$cli" gateway add "$OPENSHELL_GATEWAY_ENDPOINT" --name "$gateway" \
    --oidc-issuer "$OPENSHELL_OIDC_ISSUER" --oidc-client-id "$OPENSHELL_OIDC_CLIENT_ID"
  if [ -n "${OPENSHELL_OIDC_AUDIENCE:-}" ]; then
    set -- "$@" --oidc-audience "$OPENSHELL_OIDC_AUDIENCE"
  fi
  if [ -n "$flags" ]; then
    # shellcheck disable=SC2086
    set -- "$@" $flags
  fi
  "$@"
}

# A client-credentials token has no refresh token. `gateway login` then opens a browser
# and waits. Use the secret instead, and only after a command the cached token cannot run.
get_sandbox() {
  set +e
  # shellcheck disable=SC2086
  shown=$("$cli" sandbox get "$name" $flags 2>"$err")
  code=$?
  set -e
  return "$code"
}

if [ -n "${OPENSHELL_OIDC_CLIENT_SECRET:-}" ]; then
  if [ ! -f "$meta" ]; then
    gateway_add
  fi
  if ! get_sandbox; then
    if grep -Eq 'refresh token|gateway login|Unauthenticated|unauthenticated' "$err"; then
      rm -rf "$XDG_CONFIG_HOME/openshell/gateways/$gateway"
      gateway_add
      get_sandbox || { cat "$err" >&2; exit 1; }
    else
      cat "$err" >&2
      exit 1
    fi
  fi
elif [ -f "$meta" ]; then
  # shellcheck disable=SC2086
  "$cli" gateway login "$gateway" $flags
  get_sandbox || { cat "$err" >&2; exit 1; }
else
  echo "the gateway client secret is not set" >&2
  exit 1
fi
printf '%s\n' "$shown"
phase=$(printf '%s\n' "$shown" | sed -n 's/^[[:space:]]*[Pp]hase:[[:space:]]*\([A-Za-z]*\).*/\1/p' | head -n 1)
phase=$(printf '%s' "$phase" | tr '[:upper:]' '[:lower:]')

case $cmd in
  get) exit 0 ;;
  start)
    case $phase in
      ready) refuse "$name is Ready; start is not a restart" ;;
      provisioning|starting) refuse "$name is $phase; the gateway has not finished the previous change" ;;
      stopped|completed|error) ;;
      *) refuse "$name is ${phase:-unreadable}; the gateway starts a Stopped, Completed, or Error sandbox" ;;
    esac
    # shellcheck disable=SC2086
    "$cli" sandbox start "$name" $flags
    ;;
  stop)
    case $phase in
      stopped) echo "$name is already Stopped" ;;
      ready)
        # shellcheck disable=SC2086
        "$cli" sandbox stop "$name" $flags
        ;;
      *) refuse "$name is ${phase:-unreadable}; stop waits until the gateway reports Ready" ;;
    esac
    ;;
  *) refuse "unknown lifecycle command" ;;
esac
