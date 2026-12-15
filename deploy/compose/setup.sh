#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Writes ./.env in the project folder (root of the deploy checkout) from the
# compose block of .env.example (server rulebook ENV-WURZEL, COMPOSE).
set -euo pipefail
cd "$(dirname "$0")/../.."
umask 077

if [[ $# != 1 || ! "$1" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]]; then
  echo 'Aufruf: deploy/compose/setup.sh IMAGE_TAG (Release-Version oder sha-…-Tag)' >&2
  exit 2
fi
for existing in .env deploy/compose/.env; do
  if [[ -e "$existing" || -L "$existing" ]]; then
    hint=""; [[ "$existing" == .env ]] || hint=' Bitte nach ./.env umziehen.'
    echo "$existing gibt es schon und bleibt unverändert. Ändern: deploy/compose/settings.sh.$hint" >&2
    exit 1
  fi
done
# shellcheck source=deploy/swarm/secrets.sh
source deploy/swarm/secrets.sh
template=$(awk '/^# --- compose ---$/ { on = 1; next } /^# --- / { on = 0 } on' .env.example)
if [[ -z "$template" ]]; then
  echo 'Der Compose-Block fehlt in .env.example.' >&2
  exit 1
fi

ask() { # prompt default -> REPLY
  printf '%s%s: ' "$1" "${2:+ [$2]}"
  IFS= read -r REPLY || exit 1
  REPLY="${REPLY:-${2:-}}"
}

database_url=sqlite:////data/fleet.sqlite3
smtp_host="" smtp_from="" smtp_to="" smtp_user="" smtp_pw=""
# Questions only with a terminal; without one the values stay SQLite and no mail (settings.sh changes them).
if [[ -t 0 ]]; then
  ask 'MariaDB-Server (Host oder Host:Port, leer = SQLite im Volume)'
  if [[ -n "$REPLY" ]]; then
    db_host="$REPLY"; [[ "$db_host" == *:* ]] || db_host="$db_host:3306"
    ask 'Datenbank' fleet; db_name="$REPLY"
    ask 'Benutzer' fleet; db_user="$REPLY"
    SECRET_VALUE=""
    while [[ -z "$SECRET_VALUE" ]]; do sec_read_hidden 'Passwort' || exit 1; done
    database_url="mysql+pymysql://$(url_encode "$db_user"):$(url_encode "$SECRET_VALUE")@$db_host/$db_name?charset=utf8mb4"
  fi
  ask 'Mailserver für Alarm-Mails (leer = keiner)'; smtp_host="$REPLY"
  if [[ -n "$smtp_host" ]]; then
    ask 'Absender'; smtp_from="$REPLY"
    ask 'Empfänger (mehrere mit Komma)'; smtp_to="$REPLY"
    ask 'SMTP-Benutzer (leer = keine Anmeldung)'; smtp_user="$REPLY"
    if [[ -n "$smtp_user" ]]; then
      sec_read_hidden 'SMTP-Passwort' || exit 1; smtp_pw="$SECRET_VALUE"
    fi
  fi
  SECRET_VALUE=""
fi

key=$(sec_random_key)
tmp=$(mktemp .env.XXXXXX)
trap 'rm -f -- "$tmp"' EXIT
while IFS= read -r line || [[ -n "$line" ]]; do
  name="${line#\# }"; name="${name%%=*}"
  value=""
  case "$name" in
    FLEET_IMAGE_TAG) value="$1" ;;
    FLEET_DATABASE_URL) value="$database_url" ;;
    FLEET_BACKUP_STORAGE_DIR) value=/data/apartment-backups ;;
    FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR) value=/data/diagnostic-bundles ;;
    FLEET_TOTP_KEY) value="$key" ;;
    FLEET_ALERT_SMTP_HOST) value="$smtp_host" ;;
    FLEET_ALERT_SMTP_FROM) value="$smtp_from" ;;
    FLEET_ALERT_SMTP_TO) value="$smtp_to" ;;
    FLEET_ALERT_SMTP_USER) value="$smtp_user" ;;
    FLEET_ALERT_SMTP_PASSWORD) value="$smtp_pw" ;;
  esac
  if [[ -z "$value" ]]; then printf '%s\n' "$line"
  elif [[ "$name" == FLEET_ALERT_* ]]; then printf '%s=%s\n' "$name" "$(quote "$value")"
  else printf '%s=%s\n' "$name" "$value"
  fi
done <<< "$template" > "$tmp"
ln "$tmp" .env
echo "Angelegt: $PWD/.env (nur für dich lesbar). Als Nächstes die öffentliche Adresse mit deploy/compose/settings.sh eintragen, dann deploy/compose/update.sh ausführen."
