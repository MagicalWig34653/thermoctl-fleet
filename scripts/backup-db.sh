#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source=scripts/db-common.sh
source "$(dirname "$0")/db-common.sh"

if [[ $# != 1 || -e "$1" || -L "$1" ]]; then
  echo 'Usage: backup-db.sh NEW_SNAPSHOT_FILE (parent directory must exist)' >&2
  exit 2
fi
save_snapshot "$1"
