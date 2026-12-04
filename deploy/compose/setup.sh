#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Writes ./.env in the project folder (root of the deploy checkout) from the
# compose block of .env.example (server rulebook ENV-WURZEL, COMPOSE).
set -euo pipefail
cd "$(dirname "$0")/../.."
umask 077

if [[ $# != 1 || ! "$1" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]]; then
  echo 'Usage: deploy/compose/setup.sh IMAGE_TAG (release version or sha-… tag)' >&2
  exit 2
fi
for existing in .env deploy/compose/.env; do
  if [[ -e "$existing" || -L "$existing" ]]; then
    echo "An existing $existing was kept. Edit it directly to change settings (deploy/compose/.env: bitte nach ./.env umziehen)." >&2
    exit 1
  fi
done
template=$(awk '/^# --- compose ---$/ { on = 1; next } /^# --- / { on = 0 } on' .env.example)
if [[ -z "$template" ]]; then
  echo 'Compose block missing in .env.example.' >&2
  exit 1
fi

key=$(openssl rand -base64 32 | LC_ALL=C tr '/+' '_-')
tmp=$(mktemp .env.XXXXXX)
trap 'rm -f -- "$tmp"' EXIT
while IFS= read -r line || [[ -n "$line" ]]; do
  case "${line%%=*}" in
    FLEET_IMAGE_TAG) printf 'FLEET_IMAGE_TAG=%s\n' "$1" ;;
    FLEET_DATABASE_URL) printf '%s\n' 'FLEET_DATABASE_URL=sqlite:////data/fleet.sqlite3' ;;
    FLEET_BACKUP_STORAGE_DIR) printf '%s\n' 'FLEET_BACKUP_STORAGE_DIR=/data/apartment-backups' ;;
    FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR)
      printf '%s\n' 'FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR=/data/diagnostic-bundles'
      ;;
    FLEET_TOTP_KEY) printf 'FLEET_TOTP_KEY=%s\n' "$key" ;;
    *) printf '%s\n' "$line" ;;
  esac
done <<< "$template" > "$tmp"
ln "$tmp" .env
echo "Created $PWD/.env with mode 0600. Configure the public URL and proxy settings before running deploy/compose/update.sh."
