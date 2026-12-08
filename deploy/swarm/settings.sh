#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"

if [[ $# == 0 ]]; then
  [[ -f "$env_file" && ! -L "$env_file" ]] || fail 'Zuerst setup.sh ausführen.'
  # shellcheck source-path=SCRIPTDIR source=menu.sh
  source "$(dirname "$0")/menu.sh"
  settings_menu
  (( menu_saved )) || exit 0
  if ui_yesno 'Anwenden' 'update.sh jetzt ausführen? Das rollt Fleet neu aus.' Ausrollen Später; then
    exec "$swarm_dir/update.sh"
  fi
  echo 'Noch nicht ausgerollt. Anwenden mit: ./deploy/swarm/update.sh'
  exit 0
elif [[ $# != 1 || "$1" != --check ]]; then
  fail 'Aufruf: settings.sh [--check]'
fi
load_settings
check_override
docker secret inspect "$FLEET_TOTP_SECRET" "$FLEET_ALERTS_SECRET" >/dev/null
[[ -z "${DB_HOST:-}" ]] || docker secret inspect "$DB_PASSWORD_SECRET" >/dev/null
docker volume inspect "$volume" >/dev/null
[[ "${FLEET_PUBLIC_URL:-}" == https://* && -n "${FLEET_UI_TRUSTED_PROXIES:-}" ]] ||
  fail 'Öffentliche HTTPS-Adresse und vertrauenswürdige Proxy-IP(s)/CIDRs angeben.'
echo 'Swarm-Einstellungen und Ressourcen geprüft.'
