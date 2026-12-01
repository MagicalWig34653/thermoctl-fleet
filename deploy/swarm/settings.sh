#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"

if [[ $# == 0 ]]; then
  [[ -f "$env_file" ]] || fail 'Zuerst setup.sh ausführen.'
  "${VISUAL:-${EDITOR:-vi}}" "$env_file"
elif [[ $# != 1 || "$1" != --check ]]; then
  fail 'Aufruf: settings.sh [--check]'
fi
load_settings
check_proxy "$FLEET_PROXY_NETWORK"
docker secret inspect "$FLEET_TOTP_SECRET" "$FLEET_ALERTS_SECRET" >/dev/null
docker volume inspect "$volume" >/dev/null
[[ "${FLEET_PUBLIC_URL:-}" == https://* && -n "${FLEET_UI_TRUSTED_PROXIES:-}" ]] ||
  fail 'Öffentliche HTTPS-Adresse und vertrauenswürdige Proxy-IP(s)/CIDRs angeben.'
echo 'Swarm-Einstellungen und Ressourcen geprüft.'
