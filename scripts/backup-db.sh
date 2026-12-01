#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source=scripts/db-common.sh
source "$(dirname "$0")/db-common.sh"
umask 077

if [[ $# != 1 || -e "$1" || -L "$1" ]]; then
  echo 'Usage: backup-db.sh NEW_SNAPSHOT_FILE (parent directory must exist)' >&2
  exit 2
fi
snapshot="$1"
temp=$(mktemp -- "$(dirname -- "$snapshot")/.fleet-backup.XXXXXX")
trap 'rm -f -- "$temp"' EXIT
sqlite_transfer backup </dev/null > "$temp"
ln -- "$temp" "$snapshot"
printf 'Fleet database snapshot saved to %s\n' "$snapshot"
