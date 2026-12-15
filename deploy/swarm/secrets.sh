#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Helpers for secrets, sourced by lib.sh (setup.sh, settings.sh, update.sh) and deploy/compose/.
# Modelled on Todolino deploy/swarm/secrets.sh, Fleet's own version. A secret is typed in (hidden) or generated, the script creates it
# itself; a change creates a new secret with a versioned name (name_v2, name_v3 ...) and the old one is removed only
# after a successful rollout. Values never appear in arguments or output. Bash 3.2 compatible (Compose on macOS).

# Hidden input -> SECRET_VALUE. On a terminal the value is typed twice; empty returns at once (the caller decides).
sec_read_hidden() { # label
  local a b
  SECRET_VALUE=""
  while :; do
    printf '%s (Eingabe wird nicht angezeigt): ' "$1"; IFS= read -rs a || return 1; echo
    [ -n "$a" ] || return 0
    printf '%s (Wiederholung): ' "$1"; IFS= read -rs b || return 1; echo
    [ "$a" != "$b" ] || { SECRET_VALUE="$a"; return 0; }
    echo "  Eingaben stimmen nicht überein" >&2
  done
}

# The content of the alert secret (entrypoint.sh reads these lines) -> ALERTS_BODY.
alerts_body() { # smtp-user smtp-password webhook-urls
  ALERTS_BODY=""
  [ -z "$1" ] || ALERTS_BODY+="FLEET_ALERT_SMTP_USER=$1"$'\n'
  [ -z "$2" ] || ALERTS_BODY+="FLEET_ALERT_SMTP_PASSWORD=$2"$'\n'
  [ -z "$3" ] || ALERTS_BODY+="FLEET_ALERT_WEBHOOK_URLS=$3"$'\n'
  [ -n "$ALERTS_BODY" ] || ALERTS_BODY='# Fleet-Benachrichtigungen'$'\n'
}

# All three at once: a Swarm secret cannot be read back, so a new version holds what is typed here.
alerts_ask() {
  local user pw webhooks
  printf 'SMTP-Benutzer (leer = keine Anmeldung): '; IFS= read -r user || return 1
  sec_read_hidden "SMTP-Passwort (leer = keines)" || return 1
  pw="$SECRET_VALUE"
  printf 'Webhook-Adressen, mit Komma getrennt (Eingabe wird nicht angezeigt, leer = keine): '
  IFS= read -rs webhooks || return 1; echo
  SECRET_VALUE=""
  alerts_body "$user" "$pw" "$webhooks"
}

# shellcheck disable=SC2034 # read by settings.sh
ALERTS_REPLACE_HINT="Alle drei Werte werden ersetzt: Anmeldung am Mailserver (Benutzer und Passwort) und Webhooks. Was leer bleibt, entfällt."

# Changing the password only here lets the rollout fail: MariaDB has to know it too.
db_password_hint() { # db-user
  printf "Vor dem Rollout in MariaDB dasselbe Passwort setzen, sonst scheitert er und wird zurückgerollt:\n  ALTER USER '%s'@'%%' IDENTIFIED BY '<neues Passwort>';" "${1:-fleet}"
}

# Next free versioned name: fleet_alerts_v1 -> fleet_alerts_v2; name_without_version -> name_without_version_v2.
sec_next_name() {
  local n="$1" base ver
  if [[ $n =~ ^(.*)_v([0-9]+)$ ]]; then base="${BASH_REMATCH[1]}"; ver=$((BASH_REMATCH[2] + 1)); else base="$n"; ver=2; fi
  while docker secret inspect "${base}_v${ver}" >/dev/null 2>&1; do ver=$((ver + 1)); done
  printf '%s_v%s' "$base" "$ver"
}

# For the Compose env file (deploy/compose/).
# `$` is literal in single quotes (Compose env file); only the quote itself is escaped.
quote() { local q="'" e="\\'"; printf "'%s'" "${1//$q/$e}"; }
url_encode() {
  local LC_ALL=C s="$1" i c out=""
  for ((i = 0; i < ${#s}; i++)); do
    c="${s:i:1}"
    case "$c" in [A-Za-z0-9._~-]) out+="$c" ;; *) printf -v c '%%%02X' "$(( $(printf '%d' "'$c") & 255 ))"; out+="$c" ;; esac
  done
  printf '%s' "$out"
}
sec_random_key() { openssl rand -base64 32 | LC_ALL=C tr '/+' '_-'; } # url-safe, the form Fleet's TOTP key has

# Secrets to remove after a successful rollout (names only), next to the env file.
sec_retire_add() { # ENV_FILE NAME
  local list="$1.retire"
  if [ -f "$list" ] && grep -qxF -- "$2" "$list"; then return 0; fi
  ( umask 077; printf '%s\n' "$2" >> "$list" )
}
sec_in_use_by_tasks() { # STACK NAME: a running task (old replica during the rolling update) still mounts it
  local svc t
  for svc in $(docker service ls --filter "name=${1}_" --format '{{.Name}}' 2>/dev/null); do
    for t in $(docker service ps "$svc" --filter desired-state=running -q 2>/dev/null); do
      if docker inspect --format '{{range .Spec.ContainerSpec.Secrets}}{{.SecretName}} {{end}}' "$t" 2>/dev/null |
          grep -qw -- "$2"; then return 0; fi
    done
  done
  return 1
}
# Removes the marked secrets that the env file no longer names and no running task carries. One that is still in use
# stays marked for the next update; a failure never aborts.
sec_retire_run() { # ENV_FILE STACK
  local env="$1" stack="$2" list="$1.retire" name keep="" waited limit="${SEC_RETIRE_WAIT:-180}"
  [ -s "$list" ] || return 0
  while IFS= read -r name || [ -n "$name" ]; do
    [ -n "$name" ] || continue
    ! grep -qE "^[A-Z0-9_]*_SECRET=[\"']?${name}[\"']?\$" "$env" 2>/dev/null || continue
    docker secret inspect "$name" >/dev/null 2>&1 || continue
    waited=0
    while sec_in_use_by_tasks "$stack" "$name" && [ "$waited" -lt "$limit" ]; do sleep 3; waited=$((waited + 3)); done
    if ! sec_in_use_by_tasks "$stack" "$name" && docker secret rm "$name" >/dev/null 2>&1; then
      echo "Altes Secret '$name' entfernt."
    else
      echo "Altes Secret '$name' ist noch in Benutzung und bleibt vorerst (beim nächsten Update erneut)."
      keep+="$name"$'\n'
    fi
  done < "$list"
  printf '%s' "$keep" > "$list"
  return 0
}
