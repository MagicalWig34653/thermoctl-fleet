#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"
umask 077

(( $# != 3 )) || fail 'Das Proxy-Overlay ist kein Setup-Argument mehr: nach setup.sh FLEET_PROXY_NETWORK in ./.env setzen und override.example.yaml nach override.yaml kopieren (docs/SWARM.md).'
[[ $# == 2 || $# == 0 ]] || fail 'Aufruf: setup.sh (Menü) oder setup.sh IMAGE_REF STACK'
[[ ! -e "$env_file" && ! -L "$env_file" ]] || fail "Vorhandene Konfiguration bleibt erhalten: $env_file"
node=$(local_node)
menu=0
if [[ $# == 0 ]]; then
  menu=1
  # shellcheck source-path=SCRIPTDIR source=menu.sh
  source "$(dirname "$0")/menu.sh"
  setup_menu
  image_ref=$FLEET_IMAGE_REF
  stack=$FLEET_STACK
else
  image_ref=$1
  stack=$2
fi
valid_name "$stack" || fail 'Ungültiger Stack-Name.'
if (( menu )); then image=$menu_image; else image=$(resolve_image "$image_ref"); fi
volume="${stack}_data"
totp="${stack}_totp_v1"
alerts="${stack}_alerts_v1"

if docker service inspect "${stack}_fleet" >/dev/null 2>&1; then
  fail 'Der Stack läuft bereits. Die zugehörige ./.env im Projektordner wiederherstellen.'
fi

if ! docker secret inspect "$totp" >/dev/null 2>&1; then
  if docker volume inspect "$volume" >/dev/null 2>&1; then
    fail "Zum bestehenden Volume fehlt das TOTP-Secret $totp. Originalschlüssel wiederherstellen."
  fi
  openssl rand -base64 32 | LC_ALL=C tr '/+' '_-' | docker secret create "$totp" - >/dev/null
fi
if (( menu )); then
  # Hidden values from the menu become new secrets; the names are free ones.
  name_new_secrets
  alerts=${FLEET_ALERTS_SECRET:-$alerts}
  create_new_secrets
fi
if ! docker secret inspect "$alerts" >/dev/null 2>&1; then
  printf '# Fleet-Benachrichtigungen\n' | docker secret create "$alerts" - >/dev/null
fi

docker volume create "$volume" >/dev/null
docker run --rm --pull never --network none --user 0:0 \
  --mount "type=volume,source=$volume,target=/data" --entrypoint sh "$image" \
  -ec 'chown 10001:10001 /data; chmod 0700 /data'
# Initialise a new database. Existing databases have a separate maintenance
# path so recreating a lost configuration cannot change their schema.
snapshot_exists=$(data_run "$image" -c 'from pathlib import Path; print(Path("/data/fleet.sqlite3").is_file())' </dev/null)
if [[ "$snapshot_exists" == False ]]; then
  migrate "$image"
fi

tmp=$(mktemp "$env_file.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
# Only the swarm block of the root template (.env.example, "# --- swarm ---").
template=$(awk '/^# --- swarm ---$/ { on = 1; next } /^# --- / { on = 0 } on' "$project_dir/.env.example")
[[ -n "$template" ]] || fail "Swarm-Block fehlt in $project_dir/.env.example."
while IFS= read -r line; do
  case "${line%%=*}" in
    FLEET_IMAGE_REF) printf 'FLEET_IMAGE_REF=%s\n' "$image_ref" ;;
    FLEET_STACK) printf 'FLEET_STACK=%s\n' "$stack" ;;
    FLEET_NODE_ID) printf 'FLEET_NODE_ID=%s\n' "$node" ;;
    FLEET_TOTP_SECRET) printf 'FLEET_TOTP_SECRET=%s\n' "$totp" ;;
    FLEET_ALERTS_SECRET) printf 'FLEET_ALERTS_SECRET=%s\n' "$alerts" ;;
    *) printf '%s\n' "$line" ;;
  esac
done <<< "$template" > "$tmp"
if (( menu )); then
  FLEET_IMAGE_REF=$image_ref FLEET_NODE_ID=$node FLEET_TOTP_SECRET=$totp FLEET_ALERTS_SECRET=$alerts
  filled=$(render_env "$tmp")
  printf '%s\n' "$filled" > "$tmp"
fi
ln "$tmp" "$env_file"
if (( menu )); then
  echo "Konfiguration erstellt: $env_file. HTTPS/Proxy und Firewall für PUBLISHED_PORT einrichten (docs/SWARM.md)."
  if ui_yesno 'Anwenden' 'update.sh jetzt ausführen? Das startet Fleet.' Starten Später; then
    rm -f -- "$tmp"
    exec "$swarm_dir/update.sh"
  fi
  echo 'Noch nicht gestartet. Starten mit: ./deploy/swarm/update.sh'
  exit 0
fi
echo "Konfiguration erstellt: $env_file. HTTPS/Proxy und Firewall für PUBLISHED_PORT einrichten, dann update.sh ausführen."
