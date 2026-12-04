#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

if [[ $# != 0 && ( $# != 1 || "$1" != --check ) ]]; then
  echo 'Usage: settings.sh [--check]' >&2
  exit 2
fi
# shellcheck source=scripts/db-common.sh
source "$(dirname "$0")/../../scripts/db-common.sh"
resolve_compose_env
if [[ ! -f "$compose_env" || -L "$compose_env" ]]; then
  echo 'A regular ./.env file in the project folder is required. Run deploy/compose/setup.sh IMAGE_TAG first.' >&2
  exit 2
fi

if [[ $# == 0 ]]; then
  chmod 600 "$compose_env"
  "${VISUAL:-${EDITOR:-vi}}" "$compose_env"
  chmod 600 "$compose_env"
fi
compose config --quiet
echo 'Compose configuration is valid. Run update.sh to apply changes.'
