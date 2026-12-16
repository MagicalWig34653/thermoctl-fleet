#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Container healthcheck (config in stack.yaml, mounted as /healthcheck.sh).
# Template: Todolino deploy/swarm/healthcheck.sh; port 8000 and Fleet's one endpoint /healthz.
# Deviation: called on a manager host (the command from before) it still answers whether the service is healthy.
set -eu
if [[ "$0" == /healthcheck.sh ]]; then
  # The slim runtime has bash, but no curl.
  exec 3<>/dev/tcp/127.0.0.1/8000
  printf 'GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n' >&3
  IFS= read -r status <&3
  exec 3>&-
  [[ "$status" == *' 200 '* ]]
  exit
fi
set -o pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"
echo 'Hinweis: update.sh prüft den Stand selbst; dieser Aufruf bleibt für den Blick zwischendurch.' >&2
load_settings
healthy_task || fail "$service: kein gesunder Fleet-Task."
echo "$service: gesund mit $(service_image)."
