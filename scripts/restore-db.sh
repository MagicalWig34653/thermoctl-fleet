#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -Eeuo pipefail
# shellcheck source=scripts/db-common.sh
source "$(dirname "$0")/db-common.sh"

if [[ $# != 2 || "$1" != --replace || ! -f "$2" || ! -r "$2" || ! -s "$2" ]]; then
  echo 'Usage: restore-db.sh --replace SNAPSHOT_FILE' >&2
  exit 2
fi
compose pull fleet
compose stop fleet
trap 'echo "Restore failed. Fleet remains stopped. Check the snapshot before restarting." >&2' ERR
prepare_volume
sqlite_transfer restore < "$2"
echo 'Database restored. Fleet is stopped. Run deploy/compose/update.sh with a compatible image tag.'
