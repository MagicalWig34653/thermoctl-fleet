#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
cd "$(dirname "$0")"

if [[ $# != 0 && ( $# != 1 || "$1" != --check ) ]]; then
  echo 'Usage: settings.sh [--check]' >&2
  exit 2
fi
if [[ ! -f .env || -L .env ]]; then
  echo 'A regular .env file is required. Run setup.sh IMAGE_TAG first.' >&2
  exit 2
fi

if [[ $# == 0 ]]; then
  chmod 600 .env
  "${VISUAL:-${EDITOR:-vi}}" .env
  chmod 600 .env
fi
docker compose --env-file .env config --quiet
echo 'Compose configuration is valid. Run update.sh to apply changes.'
