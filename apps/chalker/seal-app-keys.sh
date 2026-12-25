#!/usr/bin/env bash
# Asks for the keys of the Android app's own applications at Polar and Withings (Chalker ADR 0069), and seals them into
# secrets.sealed.yaml, leaving Chalker's other secrets as they are. They are not the keys of Open Wearables.
# Refuses an empty value; never prints a secret.
# Usage: bash apps/chalker/seal-app-keys.sh <polar|withings>...
set -euo pipefail

out="${SEALED_FILE:-$(dirname "$0")/secrets.sealed.yaml}"

if [ $# -eq 0 ]; then
  echo "Usage: $0 <polar|withings>..." >&2
  exit 2
fi
for provider in "$@"; do
  case "$provider" in
    polar | withings) ;;
    *) echo "Unknown provider: $provider (polar or withings)" >&2; exit 2 ;;
  esac
done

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

keys=""
for provider in "$@"; do
  ask id "${provider^} client id"
  ask secret "${provider^} client secret" hidden
  name="Chalker__Apps__${provider^}"
  keys+="${name}__ClientId=$id"$'\n'"${name}__ClientSecret=$secret"$'\n'
done

# Merged into a copy: a failure leaves the file untouched.
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
cat "$out" > "$tmp"
printf '%s' "$keys" |
  kubectl create secret generic secrets -n chalker --dry-run=client -o yaml --from-env-file=/dev/stdin |
  kubeseal --controller-name sealed-secrets-controller --controller-namespace kube-system -o yaml --merge-into "$tmp"
cat "$tmp" > "$out"
echo "Sealed $* into $out"
