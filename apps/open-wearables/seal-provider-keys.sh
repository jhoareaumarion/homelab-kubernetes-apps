#!/usr/bin/env bash
# Asks for the Polar and Withings keys and seals them into provider-secrets.sealed.yaml.
# Refuses an empty value; never prints a secret. Usage: bash apps/open-wearables/seal-provider-keys.sh
set -euo pipefail

out="${1:-$(dirname "$0")/provider-secrets.sealed.yaml}"

ask() { # ask <variable> <prompt> [hidden]
  local value=""
  while [ -z "$value" ]; do
    if [ "${3:-}" = hidden ]; then
      read -rsp "$2 (hidden): " value || { echo "Stopped: no input." >&2; exit 1; }
      echo >&2
    else
      read -rp "$2: " value || { echo "Stopped: no input." >&2; exit 1; }
    fi
    value="$(printf '%s' "$value" | tr -d '[:space:]')"
    [ -n "$value" ] && echo "  ${#value} characters" >&2 || echo "  Empty, try again." >&2
  done
  printf -v "$1" '%s' "$value"
}

ask polar_id "Polar client id"
ask polar_secret "Polar client secret" hidden
ask withings_id "Withings client id"
ask withings_secret "Withings client secret" hidden

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "POLAR_CLIENT_ID=$polar_id" "POLAR_CLIENT_SECRET=$polar_secret" \
  "WITHINGS_CLIENT_ID=$withings_id" "WITHINGS_CLIENT_SECRET=$withings_secret" |
  kubectl create secret generic provider-secrets -n open-wearables --dry-run=client -o yaml --from-env-file=/dev/stdin |
  kubeseal --controller-name sealed-secrets-controller --controller-namespace kube-system -o yaml > "$tmp"
cat "$tmp" > "$out"
echo "Sealed into $out"
