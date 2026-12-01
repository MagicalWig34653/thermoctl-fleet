#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
cd "$(dirname "$0")"
umask 077

if [[ $# != 1 || ! "$1" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]]; then
  echo 'Usage: setup.sh IMAGE_TAG (release version or sha-… tag)' >&2
  exit 2
fi
if [[ -e .env || -L .env ]]; then
  echo 'An existing .env was kept. Edit it directly to change settings.' >&2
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
done < .env.example > "$tmp"
ln "$tmp" .env
echo 'Created .env with mode 0600. Configure the public URL and proxy settings before running update.sh.'
