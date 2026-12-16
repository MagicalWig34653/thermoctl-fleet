#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

# Usage: settings.sh            edit ./.env in the editor
#        settings.sh --check    validate it
#        settings.sh --secret DB_PASSWORD|FLEET_ALERT_SMTP_PASSWORD|FLEET_ALERT_WEBHOOK_URLS
#                               type the value (hidden, at a terminal twice; otherwise one line on stdin)
which=""
case "${1:-}:$#" in
  :0|--check:1) ;;
  --secret:2)
    case "$2" in
      DB_PASSWORD|FLEET_ALERT_SMTP_PASSWORD|FLEET_ALERT_WEBHOOK_URLS) which="$2" ;;
      *) echo '--secret kennt DB_PASSWORD, FLEET_ALERT_SMTP_PASSWORD und FLEET_ALERT_WEBHOOK_URLS.' >&2; exit 2 ;;
    esac ;;
  *) echo 'Aufruf: settings.sh [--check | --secret NAME]' >&2; exit 2 ;;
esac
# shellcheck source=scripts/db-common.sh
source "$(dirname "$0")/../../scripts/db-common.sh"
resolve_compose_env
if [[ ! -f "$compose_env" || -L "$compose_env" ]]; then
  echo 'Im Projektordner fehlt eine reguläre ./.env. Zuerst deploy/compose/setup.sh IMAGE_TAG ausführen.' >&2
  exit 2
fi

if [[ -n "$which" ]]; then
  # shellcheck source=deploy/swarm/secrets.sh
  source "$(dirname "$0")/../swarm/secrets.sh"
  label="Neuer Wert für $which"
  [[ "$which" != DB_PASSWORD ]] || label='Neues Datenbank-Passwort'
  if [[ -t 0 ]]; then sec_read_hidden "$label" || exit 1; value="$SECRET_VALUE"
  else IFS= read -r value || true; fi
  [[ -n "$value" ]] || { echo 'Kein Wert eingegeben; nichts geändert.' >&2; exit 2; }
  if [[ "$which" == DB_PASSWORD ]]; then
    url=$(sed -n 's/^FLEET_DATABASE_URL=//p' "$compose_env" | tail -n 1)
    [[ "$url" =~ ^(mysql\+pymysql://[^:@/]+:)[^@]*(@.*)$ ]] ||
      { echo 'FLEET_DATABASE_URL nennt keine externe Datenbank mit Passwort; nichts geändert.' >&2; exit 2; }
    prefix="${BASH_REMATCH[1]}" suffix="${BASH_REMATCH[2]}"
    name=FLEET_DATABASE_URL line="FLEET_DATABASE_URL=$prefix$(url_encode "$value")$suffix"
  else
    name="$which" line="$which=$(quote "$value")"
  fi
  umask 077
  tmp=$(mktemp "$compose_env.XXXXXX")
  trap 'rm -f -- "$tmp"' EXIT
  # The new line goes through the environment, never through the arguments of another program.
  found=""
  while IFS= read -r old || [[ -n "$old" ]]; do
    case "$old" in
      "$name="*|"# $name="*) [[ -n "$found" ]] || { printf '%s\n' "$line"; found=1; }
                            [[ "$old" == "# "* ]] && printf '%s\n' "$old" || true ;;
      *) printf '%s\n' "$old" ;;
    esac
  done < "$compose_env" > "$tmp"
  [[ -n "$found" ]] || printf '%s\n' "$line" >> "$tmp"
  mv -- "$tmp" "$compose_env"
  echo "$name in $compose_env gespeichert."
  if [[ "$which" == DB_PASSWORD ]]; then
    user="${prefix#mysql+pymysql://}"; db_password_hint "${user%:}"; echo
  fi
elif [[ $# == 0 ]]; then
  chmod 600 "$compose_env"
  "${VISUAL:-${EDITOR:-vi}}" "$compose_env"
  chmod 600 "$compose_env"
fi
compose config --quiet
echo 'Compose-Konfiguration ist gültig. Zum Anwenden deploy/compose/update.sh ausführen.'
