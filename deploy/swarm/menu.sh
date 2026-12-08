#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Terminal menu shared by setup.sh and settings.sh (source after lib.sh).
# Same pattern as form-backend deploy/swarm/lib.sh: whiptail or dialog on a
# terminal, plain line prompts otherwise. Nothing is written and no secret is
# created before the final confirmation.

# The terminal is checked once while loading: inside $(...) stdout never is one.
MENU_STDOUT_TTY=0
[[ ! -t 1 ]] || MENU_STDOUT_TTY=1
dialog_tool() {
  [[ -t 0 && "$MENU_STDOUT_TTY" == 1 && -z "${FLEET_PLAIN_PROMPT:-}" ]] || return 1
  command -v whiptail 2>/dev/null || command -v dialog 2>/dev/null
}
MENU_TOOL=$(dialog_tool || true)
MENU_TITLE='thermoctl-fleet'
: "${env_file:?menu.sh erst nach lib.sh einbinden}"

ALL_KEYS=(FLEET_IMAGE_REF FLEET_STACK FLEET_NODE_ID FLEET_PUBLIC_URL FLEET_UI_TRUSTED_PROXIES
  PUBLISHED_PORT FLEET_PROXY_NETWORK FLEET_CERT_FINGERPRINT FLEET_WEBAUTHN_ORIGIN
  FLEET_WEBAUTHN_RP_ID FLEET_WEBAUTHN_RP_NAME FLEET_ALERT_SMTP_HOST FLEET_ALERT_SMTP_PORT
  FLEET_ALERT_SMTP_FROM FLEET_ALERT_SMTP_TO FLEET_ALERT_SMTP_TLS_MODE FLEET_TOTP_SECRET
  FLEET_ALERTS_SECRET DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD_SECRET)
# setup.sh derives these itself: the secret names stay out of its menu, the Node-ID
# is shown but fixed (setup_menu sets both).
HIDDEN_KEYS=''
FIXED_KEYS=''
FIXED_NOTE=''
REQUIRED_KEYS=' FLEET_IMAGE_REF FLEET_STACK FLEET_NODE_ID FLEET_PUBLIC_URL FLEET_UI_TRUSTED_PROXIES FLEET_TOTP_SECRET FLEET_ALERTS_SECRET '

# Hidden values; they only ever reach `docker secret create` through stdin.
new_alerts=''
new_db_pass=''
changed=0

field_label() {
  case "$1" in
    FLEET_IMAGE_REF) echo 'Fleet-Image: sha-…-Tag, Version oder GHCR-Digest' ;;
    FLEET_STACK) echo 'Stack-Name (Kleinbuchstaben, Ziffern, - _)' ;;
    FLEET_NODE_ID) echo 'Node-ID des Daten-Managers' ;;
    FLEET_PUBLIC_URL) echo 'Öffentliche HTTPS-Adresse, z. B. https://fleet.example.org' ;;
    FLEET_UI_TRUSTED_PROXIES) echo 'Proxy-Adressen aus Sicht von Fleet (IPs/CIDRs, kommagetrennt)' ;;
    PUBLISHED_PORT) echo 'Veröffentlichter Port (leer = 28000; per Firewall schützen)' ;;
    FLEET_PROXY_NETWORK) echo 'Proxy-Overlay (nur mit override.yaml; leer = keines)' ;;
    FLEET_CERT_FINGERPRINT) echo 'Zertifikatsfingerabdruck: sha256: und 64 Hexzeichen' ;;
    FLEET_WEBAUTHN_ORIGIN) echo 'Passkey-Origin, z. B. https://fleet.example.org' ;;
    FLEET_WEBAUTHN_RP_ID) echo 'Passkey RP-ID (nur Hostname)' ;;
    FLEET_WEBAUTHN_RP_NAME) echo 'Passkey-Anzeigename' ;;
    FLEET_ALERT_SMTP_HOST) echo 'SMTP-Server für Alarme' ;;
    FLEET_ALERT_SMTP_PORT) echo 'SMTP-Port' ;;
    FLEET_ALERT_SMTP_FROM) echo 'Absenderadresse' ;;
    FLEET_ALERT_SMTP_TO) echo 'Empfänger (kommagetrennt)' ;;
    FLEET_ALERT_SMTP_TLS_MODE) echo 'SMTP-TLS: starttls oder implicit (leer = starttls)' ;;
    FLEET_TOTP_SECRET) echo 'Name des Docker-Secrets mit dem TOTP-Schlüssel' ;;
    FLEET_ALERTS_SECRET) echo 'Name des Docker-Secrets für Benachrichtigungen' ;;
    DB_HOST) echo 'Adresse der MariaDB, Hostname oder IP (leer = SQLite)' ;;
    DB_PORT) echo 'Port der MariaDB (leer = 3306)' ;;
    DB_NAME) echo 'Name der Datenbank (leer = fleet)' ;;
    DB_USER) echo 'Datenbank-Benutzer (leer = fleet)' ;;
    DB_PASSWORD_SECRET) echo 'Name des Docker-Secrets mit dem Datenbank-Passwort' ;;
  esac
}

# Short German name: what the overview, the summary and the messages show.
field_name() {
  case "$1" in
    FLEET_IMAGE_REF) echo 'Fleet-Image' ;;
    FLEET_STACK) echo 'Stack-Name' ;;
    FLEET_NODE_ID) echo 'Node-ID' ;;
    FLEET_PUBLIC_URL) echo 'Öffentliche Adresse' ;;
    FLEET_UI_TRUSTED_PROXIES) echo 'Vertraute Proxys' ;;
    PUBLISHED_PORT) echo 'Veröffentlichter Port' ;;
    FLEET_PROXY_NETWORK) echo 'Proxy-Netz' ;;
    FLEET_CERT_FINGERPRINT) echo 'Zertifikatsabdruck' ;;
    FLEET_WEBAUTHN_ORIGIN) echo 'Passkey-Adresse' ;;
    FLEET_WEBAUTHN_RP_ID) echo 'Passkey-Domain' ;;
    FLEET_WEBAUTHN_RP_NAME) echo 'Passkey-Anzeigename' ;;
    FLEET_ALERT_SMTP_HOST) echo 'SMTP-Server' ;;
    FLEET_ALERT_SMTP_PORT) echo 'SMTP-Port' ;;
    FLEET_ALERT_SMTP_FROM) echo 'Alarm-Absender' ;;
    FLEET_ALERT_SMTP_TO) echo 'Alarm-Empfänger' ;;
    FLEET_ALERT_SMTP_TLS_MODE) echo 'SMTP-Verschlüsselung' ;;
    FLEET_TOTP_SECRET) echo 'Secret TOTP-Schlüssel' ;;
    FLEET_ALERTS_SECRET) echo 'Secret Benachrichtigungen' ;;
    DB_HOST) echo 'DB-Server' ;;
    DB_PORT) echo 'DB-Port' ;;
    DB_NAME) echo 'Datenbankname' ;;
    DB_USER) echo 'DB-Benutzer' ;;
    DB_PASSWORD_SECRET) echo 'Secret DB-Passwort' ;;
    ALERTS) echo 'SMTP-Zugang/Webhooks' ;;
    DB_PASSWORD) echo 'DB-Passwort' ;;
    *) echo "$1" ;;
  esac
}

# What each setting is for (shown in the edit dialog and searched).
field_help() {
  case "$1" in
    FLEET_IMAGE_REF) echo 'Welche Fleet-Version läuft. Nur feste Versionen: sha-Tag, Versionsnummer oder GHCR-Digest, nie „latest“.' ;;
    FLEET_STACK) echo 'Name des Docker-Stacks. Service, Datenvolume und Secrets heißen danach; nach der Installation nicht mehr ändern.' ;;
    FLEET_NODE_ID) echo 'Der Swarm-Manager, auf dem Fleet läuft und dessen lokales Volume die Daten hält. Die Skripte laufen nur dort.' ;;
    FLEET_PUBLIC_URL) echo 'Unter dieser HTTPS-Adresse erreicht man Fleet im Browser. Sie steht in Links und Alarm-Mails.' ;;
    FLEET_UI_TRUSTED_PROXIES) echo 'Adressen der Proxys direkt vor Fleet, aus Sicht von Fleet: über den veröffentlichten Port das ingress-Subnetz, über das Overlay dessen Subnetz.' ;;
    PUBLISHED_PORT) echo 'Port, auf dem Swarm Fleet an jedem Node veröffentlicht (Standard 28000). Per Firewall nur für den Reverse Proxy erreichbar machen.' ;;
    FLEET_PROXY_NETWORK) echo 'Vorhandenes Docker-Overlay, über das ein Proxy Fleet intern erreicht. Nur zusammen mit override.yaml; leer = kein Overlay.' ;;
    FLEET_CERT_FINGERPRINT) echo 'Optional: SHA-256-Fingerabdruck des aktuellen Zertifikats der öffentlichen Adresse.' ;;
    FLEET_WEBAUTHN_ORIGIN) echo 'Optional, für Passkeys: die Adresse, unter der der Browser Fleet öffnet (https://host, ohne Pfad).' ;;
    FLEET_WEBAUTHN_RP_ID) echo 'Optional, für Passkeys: Domain, an die der Passkey gebunden ist (nur Hostname). Ein späterer Wechsel macht Passkeys ungültig.' ;;
    FLEET_WEBAUTHN_RP_NAME) echo 'Optional, für Passkeys: Name, den der Browser beim Anlegen und Anmelden anzeigt.' ;;
    FLEET_ALERT_SMTP_HOST) echo 'Optional: Mailserver, über den Fleet Alarme verschickt. Benutzer und Passwort stehen im Alarm-Secret.' ;;
    FLEET_ALERT_SMTP_PORT) echo 'Port des Mailservers, meist 587 (starttls) oder 465 (implicit).' ;;
    FLEET_ALERT_SMTP_FROM) echo 'Absenderadresse der Alarm-Mails.' ;;
    FLEET_ALERT_SMTP_TO) echo 'Wer die Alarm-Mails bekommt, mehrere Adressen mit Komma trennen.' ;;
    FLEET_ALERT_SMTP_TLS_MODE) echo 'Wie die Verbindung zum Mailserver verschlüsselt wird: starttls (Standard) oder implicit.' ;;
    FLEET_TOTP_SECRET) echo 'Name des Docker-Secrets mit dem TOTP-Schlüssel für die Anmeldung. Legt setup.sh an.' ;;
    FLEET_ALERTS_SECRET) echo 'Name des Docker-Secrets mit SMTP-Zugang und Webhook-Adressen. Ein Secret lässt sich nicht ändern, darum entsteht bei Änderungen ein neues.' ;;
    DB_HOST) echo 'Externe MariaDB: Adresse, unter der der Container den Server erreicht (nicht localhost), ohne TLS. Leer = SQLite im Datenvolume; ein Wechsel nimmt keine Daten mit.' ;;
    DB_PORT) echo 'Port der MariaDB, Standard 3306.' ;;
    DB_NAME) echo 'Datenbank, die Fleet allein gehört. Sie muss vorher angelegt sein.' ;;
    DB_USER) echo 'Datenbank-Benutzer mit allen Rechten auf diese Datenbank.' ;;
    DB_PASSWORD_SECRET) echo 'Name des Docker-Secrets mit dem Datenbank-Passwort. Entsteht beim Eingeben des Passworts von selbst.' ;;
    ALERTS) echo 'SMTP-Benutzer, SMTP-Passwort und Webhook-Adressen. Sie landen in einem neuen Docker-Secret und sind danach nie lesbar.' ;;
    DB_PASSWORD) echo 'Passwort der MariaDB. Es wird geprüft und landet in einem neuen Docker-Secret, nie in ./.env.' ;;
  esac
}
# Categories of the main menu; ALERTS and DB_PASSWORD are entries like settings.
CATEGORIES=(GRUND NETZ PASSKEY ALARM DATEN)
category_name() {
  case "$1" in
    GRUND) echo 'Grunddaten' ;;
    NETZ) echo 'Netz und Adresse' ;;
    PASSKEY) echo 'Anmeldung (Passkey)' ;;
    ALARM) echo 'Alarm-Mails und Webhooks' ;;
    DATEN) echo 'Datenbank und Secrets' ;;
  esac
}
category_entries() {
  case "$1" in
    GRUND) echo FLEET_IMAGE_REF FLEET_STACK FLEET_NODE_ID ;;
    NETZ) echo FLEET_PUBLIC_URL FLEET_UI_TRUSTED_PROXIES PUBLISHED_PORT FLEET_PROXY_NETWORK FLEET_CERT_FINGERPRINT ;;
    PASSKEY) echo FLEET_WEBAUTHN_ORIGIN FLEET_WEBAUTHN_RP_ID FLEET_WEBAUTHN_RP_NAME ;;
    ALARM) echo FLEET_ALERT_SMTP_HOST FLEET_ALERT_SMTP_PORT FLEET_ALERT_SMTP_FROM FLEET_ALERT_SMTP_TO FLEET_ALERT_SMTP_TLS_MODE ALERTS ;;
    DATEN) echo DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD DB_PASSWORD_SECRET FLEET_TOTP_SECRET FLEET_ALERTS_SECRET ;;
  esac
}
category_of() {
  local cat
  for cat in "${CATEGORIES[@]}"; do
    [[ " $(category_entries "$cat") " != *" $1 "* ]] || { echo "$cat"; return; }
  done
}
visible_entries() { # category -> its entries without the hidden ones
  local key
  for key in $(category_entries "$1"); do [[ "$HIDDEN_KEYS" == *" $key "* ]] || echo "$key"; done
}
# The Node-ID is the one value nobody knows by heart: show the local manager.
node_hint() { # key -> what the local manager is (FLEET_NODE_ID only)
  [[ "$1" == FLEET_NODE_ID ]] || return 0
  local manager id host
  # shellcheck disable=SC2034 # same format as local_node in lib.sh
  read -r manager id <<< "$(docker info --format '{{.Swarm.ControlAvailable}} {{.Swarm.NodeID}}' 2>/dev/null || true)"
  [[ -n "${id:-}" ]] || return 0
  host=$(docker node inspect self --format '{{.Description.Hostname}}' 2>/dev/null || true)
  host=${host:+ ($host)}
  echo "Dieser Manager: $id$host"
  [[ -z "${FLEET_NODE_ID-}" || "$FLEET_NODE_ID" == "$id" ]] ||
    echo "Achtung: Der Wert in ./.env weicht vom lokalen Manager $id$host ab. Die Skripte auf dem Manager mit der Node-ID $FLEET_NODE_ID ausführen (docker node ls)."
}
# name value, in two columns (padded by characters, not bytes: umlauts).
entry_line() { printf '%s%*s%s' "$1" $((27 - ${#1})) '' "$2"; }

# 0 = acceptable, otherwise the reason in FIELD_ERR.
field_ok() {
  local key=$1 v=$2 repository=ghcr.io/magicalwig34653/thermoctl-fleet
  local tag='(sha-[0-9a-f]{7,40}|[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?)'
  FIELD_ERR=''
  if [[ -z "$v" ]]; then
    [[ "$REQUIRED_KEYS" != *" $key "* ]] || FIELD_ERR='Pflichtfeld'
  elif [[ "$v" == -* || "$v" == *[[:cntrl:]]* ]]; then
    FIELD_ERR='Darf nicht mit - beginnen und keine Steuerzeichen enthalten'
  else
    case "$key" in
      FLEET_IMAGE_REF)
        [[ "${FLEET_SWARM_LOCAL_IMAGES:-0}" == 1 || "$v" =~ ^$tag$ || "$v" =~ ^$repository:$tag$ ||
          "$v" =~ ^$repository@sha256:[0-9a-f]{64}$ ]] || FIELD_ERR='sha-…-Tag, Version oder GHCR-Digest (kein latest)' ;;
      FLEET_STACK|FLEET_PROXY_NETWORK) valid_name "$v" || FIELD_ERR='Kleinbuchstaben, Ziffern, - _' ;;
      DB_HOST|DB_PORT|DB_NAME|DB_USER) valid_db_value "$key" "$v" || FIELD_ERR=$DB_ERR ;;
      FLEET_NODE_ID|FLEET_TOTP_SECRET|FLEET_ALERTS_SECRET|DB_PASSWORD_SECRET)
        [[ "$v" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || FIELD_ERR='Buchstaben, Ziffern, _ . -' ;;
      PUBLISHED_PORT|FLEET_ALERT_SMTP_PORT)
        [[ "$v" =~ ^[1-9][0-9]{0,4}$ && "$v" -le 65535 ]] || FIELD_ERR='Port 1 bis 65535' ;;
      FLEET_PUBLIC_URL) [[ "$v" =~ ^https://[^[:space:]/]+(/[^[:space:]]*)?$ ]] || FIELD_ERR='Form https://host' ;;
      FLEET_WEBAUTHN_ORIGIN) [[ "$v" =~ ^https://[^[:space:]/]+$ ]] || FIELD_ERR='Form https://host[:port], ohne Pfad' ;;
      FLEET_WEBAUTHN_RP_ID|FLEET_ALERT_SMTP_HOST) [[ "$v" =~ ^[A-Za-z0-9.:-]+$ ]] || FIELD_ERR='Nur Hostname' ;;
      FLEET_UI_TRUSTED_PROXIES)
        [[ "$v" =~ ^[0-9A-Fa-f:.]+(/[0-9]{1,3})?(\ *,\ *[0-9A-Fa-f:.]+(/[0-9]{1,3})?)*$ ]] || FIELD_ERR='IPs oder CIDRs, kommagetrennt' ;;
      FLEET_CERT_FINGERPRINT) [[ "$v" =~ ^sha256:[0-9a-f]{64}$ ]] || FIELD_ERR='sha256: und 64 Hexzeichen (klein)' ;;
      FLEET_ALERT_SMTP_FROM|FLEET_ALERT_SMTP_TO) [[ "$v" == *?@?* ]] || FIELD_ERR='E-Mail-Adresse erwartet' ;;
      FLEET_ALERT_SMTP_TLS_MODE) [[ "$v" == starttls || "$v" == implicit ]] || FIELD_ERR='starttls oder implicit' ;;
    esac
  fi
  [[ -z "$FIELD_ERR" ]]
}

# ---- UI: whiptail/dialog or plain lines. ----
ui_run() { # whiptail/dialog call; the answer lands in UI_OUT
  local rows cols cancel=${UI_CANCEL:-Abbrechen}
  local -a buttons
  rows=$(stty size 2>/dev/null | awk '{print $1}' || true)
  cols=$(stty size 2>/dev/null | awk '{print $2}' || true)
  [[ "$rows" =~ ^[0-9]+$ && "$rows" -ge 14 ]] || rows=24
  [[ "$cols" =~ ^[0-9]+$ && "$cols" -ge 50 ]] || cols=80
  UI_H=$((rows - 2)); (( UI_H <= 30 )) || UI_H=30
  UI_W=$((cols - 4)); (( UI_W <= 100 )) || UI_W=100
  if [[ "${MENU_TOOL##*/}" == dialog ]]; then
    buttons=(--cr-wrap --no-collapse --ok-label OK --cancel-label "$cancel" --yes-label "${UI_YES:-Ja}" --no-label "${UI_NO:-Zurück}")
  else
    buttons=(--ok-button OK --cancel-button "$cancel" --yes-button "${UI_YES:-Ja}" --no-button "${UI_NO:-Zurück}")
  fi
  local kind=$1 title=$2 text=$3
  shift 3
  local -a size=("$UI_H" "$UI_W") extra=()
  case "$kind" in
    --inputbox|--passwordbox) size=(15 "$UI_W") ;;
    --menu)
      extra=($((UI_H - 8)))
      # The tags are internal; the list shows the German names only.
      if [[ "${MENU_TOOL##*/}" == dialog ]]; then buttons+=(--no-tags); else buttons+=(--notags); fi ;;
    --msgbox|--yesno)
      # whiptail keeps the focus on scrollable text, so only scroll long texts.
      local line count=0
      while IFS= read -r line; do count=$((count + 1)); done <<< "$text" # blank lines count too
      [[ "${MENU_TOOL##*/}" == dialog ]] || (( count <= UI_H - 8 )) || buttons+=(--scrolltext) ;;
  esac
  UI_OUT=$("$MENU_TOOL" --backtitle "$MENU_TITLE" "${buttons[@]}" ${UI_DEFAULT:+--default-item "$UI_DEFAULT"} \
    ${UI_DEFAULT_NO:+--defaultno} --title "$title" "$kind" "$text" "${size[@]}" ${extra[@]+"${extra[@]}"} "$@" 3>&1 1>&2 2>&3)
}

read_line() { IFS= read -r UI_OUT || fail $'\nEingabe beendet; nichts geändert.'; }

ui_msg() { # title text
  if [[ -n "$MENU_TOOL" ]]; then ui_run --msgbox "$1" "$2" || true
  else printf '\n== %s ==\n%s\n' "$1" "$2"; fi
}

ui_yesno() { # title text yes-button no-button; default is always "no"
  if [[ -n "$MENU_TOOL" ]]; then
    UI_DEFAULT_NO=1 UI_YES=$3 UI_NO=$4 ui_run --yesno "$1" "$2"
  else
    printf '\n== %s ==\n%s [j/N]: ' "$1" "$2"
    IFS= read -r UI_OUT || UI_OUT='' # end of input = no
    [[ "$UI_OUT" == [jJ] ]]
  fi
}

ui_hidden() { # label -> UI_OUT, never echoed
  if [[ -n "$MENU_TOOL" ]]; then
    ui_run --passwordbox 'Verdeckte Eingabe' "$1"
  else
    printf '%s (verdeckt): ' "$1"
    IFS= read -rs UI_OUT || fail $'\nEingabe beendet; nichts geändert.'
    echo
  fi
}

edit_field() { # key; invalid = ask again, cancel = unchanged
  local key=$1 value=${!1-} error='' info hint
  info=$(field_help "$key")
  hint=$(node_hint "$key")
  [[ -z "$hint" ]] || info+=$'\n'$hint
  while :; do
    if [[ -n "$MENU_TOOL" ]]; then
      ui_run --inputbox "$(field_name "$key")" "$info
Eingabe: $(field_label "$key")
In ./.env: $key${error:+
Eingabe ungültig: $error}" "$value" || return 0
    else
      printf '\n%s\nEingabe: %s\nIn ./.env: %s\n%s [%s] (leer = behalten, - = löschen): ' \
        "$info" "$(field_label "$key")" "$key" "$(field_name "$key")" "$value"
      read_line
      [[ -n "$UI_OUT" ]] || UI_OUT=$value
      [[ "$UI_OUT" != - ]] || UI_OUT=''
    fi
    if field_ok "$key" "$UI_OUT"; then break; fi
    error=$FIELD_ERR
    value=$UI_OUT
    [[ -n "$MENU_TOOL" ]] || echo "Ungültig: $error" >&2
  done
  [[ "$UI_OUT" == "${!key-}" ]] || changed=1
  printf -v "$key" '%s' "$UI_OUT"
}
edit_alerts() {
  local lines='' name label
  ui_msg 'Benachrichtigungen' 'Legt ein neues Docker-Secret an, das das bisherige vollständig ersetzt. Alte Werte sind nicht lesbar: alle benötigten neu eingeben, leer = weglassen.'
  for name in FLEET_ALERT_SMTP_USER FLEET_ALERT_SMTP_PASSWORD FLEET_ALERT_WEBHOOK_URLS; do
    case "$name" in
      *USER) label='SMTP-Benutzer' ;;
      *PASSWORD) label='SMTP-Passwort' ;;
      *) label='Webhook-URLs (kommagetrennt)' ;;
    esac
    ui_hidden "$label" || return 0
    [[ -z "$UI_OUT" ]] || lines+="$name=$UI_OUT"$'\n'
  done
  UI_OUT=''
  [[ -z "$lines" ]] || { new_alerts=$lines; changed=1; }
}

edit_db_password() {
  ui_hidden 'Passwort der MariaDB (leer = unverändert)' || return 0
  [[ -n "$UI_OUT" ]] || return 0
  new_db_pass=$UI_OUT
  UI_OUT=''
  changed=1
}

# A new password is tried with Fleet's image before anything is saved; an empty
# database gets its tables.
database_checked() { # image reference or resolved image
  [[ -n "${DB_HOST-}" && -n "$new_db_pass" ]] || return 0
  local image output
  image=$(resolve_image "$1") || { ui_msg 'Image nicht ladbar' "$1 konnte nicht geladen werden."; return 1; }
  output=$(
    export DB_HOST "DB_PORT=${DB_PORT:-3306}" "DB_NAME=${DB_NAME:-fleet}" "DB_USER=${DB_USER:-fleet}"
    database_run "$image" "$new_db_pass" prepare 2>&1
  ) || { ui_msg 'Datenbank nicht nutzbar' "$output"; return 1; }
}

# ---- Values, validation, writing. ----
load_values() { # file; read literally, never executed
  local line key
  unset "${ALL_KEYS[@]}"
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" == *=* && "$line" != '#'* ]] || continue
    key=${line%%=*}
    [[ " ${ALL_KEYS[*]} " != *" $key "* ]] || printf -v "$key" '%s' "${line#*=}"
  done < "$1"
}

render_env() { # template or current file -> same file with the menu values
  local line key seen=' '
  while IFS= read -r line || [[ -n "$line" ]]; do
    key=${line%%=*}
    if [[ "$line" == *=* && "$line" != '#'* && " ${ALL_KEYS[*]} " == *" $key "* ]]; then
      printf '%s=%s\n' "$key" "${!key-}"
      seen+="$key "
    else
      printf '%s\n' "$line"
    fi
  done < "$1"
  for key in "${ALL_KEYS[@]}"; do
    [[ "$seen" == *" $key "* || -z "${!key-}" ]] || printf '%s=%s\n' "$key" "${!key}"
  done
}

# Pending hidden values get their secret name just before the confirmation.
name_new_secrets() {
  [[ -z "$new_alerts" ]] || FLEET_ALERTS_SECRET=$(free_secret_name alerts)
  [[ -z "$new_db_pass" ]] || DB_PASSWORD_SECRET=$(free_secret_name db_password)
}

create_new_secrets() {
  if [[ -n "$new_alerts" ]]; then
    printf '%s' "$new_alerts" | docker secret create "$FLEET_ALERTS_SECRET" - >/dev/null
  fi
  if [[ -n "$new_db_pass" ]]; then
    printf '%s' "$new_db_pass" | docker secret create "$DB_PASSWORD_SECRET" - >/dev/null
  fi
  new_alerts=''
  new_db_pass=''
}

state_of() { # key -> what the menu shows
  local value=${!1-}
  if [[ -n "$value" ]]; then echo "$value"
  elif [[ "$REQUIRED_KEYS" == *" $1 "* ]]; then echo '(fehlt, Pflicht)'
  else echo '(leer)'; fi
}

hidden_state() { [[ -n "$1" ]] && echo 'neu eingegeben (verdeckt), noch nicht angelegt' || echo "$2"; }

# menu_pick TITLE TEXT TAG DESCRIPTION ... -> MENU_SEL; 1 = leave the menu
menu_pick() {
  local title=$1 text=$2 i n=0
  shift 2
  if [[ -n "$MENU_TOOL" ]]; then
    UI_DEFAULT=${MENU_SEL:-} UI_CANCEL=${MENU_BACK:+Zurück} ui_run --menu "$title" "$text" "$@" || return 1
    MENU_SEL=$UI_OUT
    return 0
  fi
  local -a tags=()
  printf '\n== %s ==\n%s\n' "$title" "$text"
  for (( i=1; i<$#; i+=2 )); do
    n=$((n + 1))
    tags+=("${!i}")
    local next=$((i + 1))
    printf '%2d) %s\n' "$n" "${!next}"
  done
  local hint='s = speichern, q = abbrechen'
  [[ " ${tags[*]} " != *' INSTALL '* ]] || hint='i = installieren, q = abbrechen'
  [[ -z "${MENU_BACK:-}" ]] || hint='q = zurück'
  while :; do
    printf 'Nummer (%s): ' "$hint"
    read_line
    case "$UI_OUT" in
      q) return 1 ;;
      s) MENU_SEL=SAVE ;;
      i) MENU_SEL=INSTALL ;;
      *)
        if [[ "$UI_OUT" =~ ^[1-9][0-9]?$ && "$UI_OUT" -le $n ]]; then MENU_SEL=${tags[UI_OUT - 1]}
        else MENU_SEL=$UI_OUT; fi ;;
    esac
    [[ " ${tags[*]} " != *" $MENU_SEL "* ]] || return 0
    echo "Unbekannte Auswahl: $UI_OUT" >&2
  done
}

item_state() { # key -> what the list shows
  case "$1" in
    ALERTS) hidden_state "$new_alerts" 'neu setzen (verdeckt)' ;;
    DB_PASSWORD) hidden_state "$new_db_pass" 'neu setzen (verdeckt)' ;;
    *)
      if [[ "$FIXED_KEYS" == *" $1 "* ]]; then echo "$(state_of "$1") (nur Anzeige)"; else state_of "$1"; fi ;;
  esac
}
menu_items() { # keys... -> ITEMS
  local key
  ITEMS=()
  for key in "$@"; do ITEMS+=("$key" "$(entry_line "$(field_name "$key")" "$(item_state "$key")")"); done
}
# Main menu: search, then one line per category with its open required values.
main_items() {
  local cat key n missing text
  local -a keys
  ITEMS=(SEARCH 'Suchen … (Name, Beschreibung oder Variable)')
  for cat in "${CATEGORIES[@]}"; do
    # shellcheck disable=SC2207 # entry names never contain blanks or globs
    keys=($(visible_entries "$cat"))
    n=${#keys[@]}
    missing=0
    for key in "${keys[@]}"; do
      [[ "$REQUIRED_KEYS" != *" $key "* || -n "${!key-}" ]] || missing=$((missing + 1))
    done
    text="$n Werte"
    (( n != 1 )) || text='1 Wert'
    if (( missing == 1 )); then text+=', 1 Pflichtwert fehlt'
    elif (( missing > 1 )); then text+=", $missing Pflichtwerte fehlen"; fi
    ITEMS+=("$cat" "$(entry_line "$(category_name "$cat")" "$text")")
  done
}
edit_entry() {
  if [[ "$FIXED_KEYS" == *" $1 "* ]]; then
    local hint
    hint=$(node_hint "$1")
    ui_msg "$(field_name "$1")" "$(field_help "$1")${hint:+
$hint}


$FIXED_NOTE"
    return 0
  fi
  case "$1" in
    ALERTS) edit_alerts ;;
    DB_PASSWORD) edit_db_password ;;
    *) edit_field "$1" ;;
  esac
}
category_menu() { # category: edit entries until "back"
  local MENU_SEL='' MENU_BACK=1 # local: the main menu keeps its own selection
  local -a keys
  # shellcheck disable=SC2207 # entry names never contain blanks or globs
  keys=($(visible_entries "$1"))
  while :; do
    menu_items "${keys[@]}"
    menu_pick "$(category_name "$1")" "Wert wählen, um ihn zu ändern${FIXED_KEYS:+ (Node-ID nur Anzeige)}; Zurück führt ins Hauptmenü." "${ITEMS[@]}" || return 0
    edit_entry "$MENU_SEL"
  done
}
# Case-insensitive match of the term in name, description, label and variable.
search_matches() { # term -> entries, one per line
  local term cat key text
  term=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  for cat in "${CATEGORIES[@]}"; do
    for key in $(visible_entries "$cat"); do
      text=$(printf '%s %s %s %s' "$key" "$(field_name "$key")" "$(field_help "$key")" "$(field_label "$key")" |
        tr '[:upper:]' '[:lower:]')
      [[ "$text" != *"$term"* ]] || echo "$key"
    done
  done
}
search_menu() {
  local MENU_SEL='' MENU_BACK=1 term
  local -a keys
  if [[ -n "$MENU_TOOL" ]]; then
    ui_run --inputbox 'Suche' 'Name, Beschreibung oder Variable. Leer lassen oder Abbrechen führt zurück.' '' || return 0
  else
    printf '\nSuche in Name, Beschreibung und Variable (leer = zurück): '
    read_line
  fi
  term=$UI_OUT
  [[ -n "${term//[[:space:]]/}" ]] || return 0
  while :; do
    # shellcheck disable=SC2207 # entry names never contain blanks or globs
    keys=($(search_matches "$term"))
    if (( ${#keys[@]} == 0 )); then
      # shellcheck disable=SC1111 # German quotation marks on purpose
      ui_msg 'Keine Treffer' "Keine Treffer für „$term“."
      return 0
    fi
    menu_items "${keys[@]}"
    menu_pick "Suche: $term" "${#keys[@]} Treffer. Wert wählen, um ihn zu ändern." "${ITEMS[@]}" || return 0
    edit_entry "$MENU_SEL"
  done
}
open_main_entry() { # SEARCH or a category
  case "$1" in
    SEARCH) search_menu ;;
    *) category_menu "$1" ;;
  esac
}
missing_required() { # keys... -> one line per empty required value
  local key
  for key in "$@"; do
    [[ "$REQUIRED_KEYS" != *" $key "* || -n "${!key-}" ]] || echo "$(field_name "$key"): Pflichtwert fehlt"
  done
}

# Same checks as update.sh (load_settings, check_override) on the candidate file.
candidate_problems() { # file
  (
    declare "env_file=$1" # only inside this subshell
    unset "${ALL_KEYS[@]}"
    load_settings
    check_override
  ) 2>&1 || true
}

settings_problems() { # candidate
  local name problems
  problems=$(missing_required "${ALL_KEYS[@]}")
  [[ -z "$problems" ]] || { echo "$problems"; return; }
  problems=$(candidate_problems "$1")
  [[ -z "$problems" ]] || { echo "$problems"; return; }
  docker volume inspect "${FLEET_STACK}_data" >/dev/null 2>&1 || echo "Volume ${FLEET_STACK}_data fehlt"
  [[ -z "$new_db_pass" || -n "${DB_HOST-}" ]] || echo 'DB-Passwort: ohne DB-Server wird es nicht benutzt'
  [[ -z "${DB_HOST-}" || -n "${DB_PASSWORD_SECRET-}" ]] || echo 'DB-Passwort: Pflichtwert fehlt'
  for name in FLEET_TOTP_SECRET FLEET_ALERTS_SECRET DB_PASSWORD_SECRET; do
    [[ "$name" != FLEET_ALERTS_SECRET || -z "$new_alerts" ]] || continue
    [[ "$name" != DB_PASSWORD_SECRET || ( -z "$new_db_pass" && -n "${DB_HOST-}" ) ]] || continue
    [[ -z "${!name-}" ]] || docker secret inspect "${!name}" >/dev/null 2>&1 || echo "$(field_name "$name"): Docker-Secret ${!name} fehlt"
  done
}

# One line "name: old → new" per changed value, compared with ./.env.
change_summary() {
  local key old new
  for key in "${ALL_KEYS[@]}"; do
    old=$(load_values "$env_file"; printf '%s' "${!key-}")
    new=${!key-}
    [[ "$old" == "$new" ]] || printf '%s: %s → %s\n' "$(field_name "$key")" "${old:-(leer)}" "${new:-(leer)}"
  done
}

# Leaving either menu: ask first if something was entered.
confirm_discard() {
  [[ "$changed" == 0 ]] || ui_yesno 'Abbrechen' 'Änderungen verwerfen?' Verwerfen Zurück
}

# Menu of settings.sh. Sets menu_saved=1 after ./.env was written. Call it as a
# plain command: behind || or if, set -e would be off and a failing step ignored.
settings_menu() {
  local candidate problems summary note
  menu_saved=0
  load_values "$env_file"
  # Not a setting but where the data volume lives: shown, never edited here.
  FIXED_KEYS=' FLEET_NODE_ID '
  FIXED_NOTE='Die Node-ID ist keine Einstellung und lässt sich nicht ändern. Weicht sie vom lokalen Manager ab, das Skript auf dem Manager mit dieser Node-ID ausführen; docker node ls zeigt die Kennungen der Manager.'
  candidate=$(umask 077 && mktemp "$env_file.XXXXXX")
  # shellcheck disable=SC2064 # expand now: candidate is local
  trap "rm -f -- '$candidate'" EXIT
  while :; do
    main_items
    ITEMS+=(SAVE 'Speichern: Änderungen prüfen')
    if ! menu_pick 'Einstellungen' "$env_file: Bereich wählen oder suchen." "${ITEMS[@]}"; then
      if confirm_discard; then
        echo 'Nichts geändert.'
        return 0
      fi
      continue
    fi
    if [[ "$MENU_SEL" != SAVE ]]; then
      open_main_entry "$MENU_SEL"
      continue
    fi
    name_new_secrets
    render_env "$env_file" > "$candidate"
    problems=$(settings_problems "$candidate")
    if [[ -n "$problems" ]]; then
      ui_msg 'Noch nicht speicherbar' "$problems"
      continue
    fi
    summary=$(change_summary)
    if [[ -z "$summary" && -z "$new_alerts$new_db_pass" ]]; then
      echo 'Keine Änderungen.'
      return 0
    fi
    note=''
    [[ -z "$new_alerts$new_db_pass" ]] || note=$'\n\nNeu eingegebene Geheimnisse kommen in ein neues Docker-Secret, weil sich ein\nvorhandenes nicht ändern lässt. Darum wechselt der Secret-Name von selbst.'
    ui_yesno 'Änderungen' "So ändert sich $env_file (alt → neu):

$summary$note

Speichern?" Speichern Zurück || continue
    database_checked "$FLEET_IMAGE_REF" || continue
    create_new_secrets
    mv -- "$candidate" "$env_file"
    # The line prompt already printed the changes; a dialog screen is gone now.
    printf 'Gespeichert: %s\n' "$env_file"
    [[ -z "$MENU_TOOL" ]] || printf '%s\n' "$summary"
    # shellcheck disable=SC2034 # read by settings.sh
    menu_saved=1
    return 0
  done
}

# What update.sh would reject later.
setup_problems() {
  stack_problem "$FLEET_STACK"
  (check_override) 2>&1 || true
  [[ -z "${DB_HOST-}" || -n "$new_db_pass" ]] || echo 'DB-Passwort: Pflichtwert fehlt'
}

# Menu of setup.sh: returns once "Jetzt installieren" is confirmed.
setup_menu() {
  local key problems summary
  local -a keys=()
  unset "${ALL_KEYS[@]}"
  FLEET_STACK=thermoctl-fleet
  FLEET_NODE_ID=${node:?setup.sh liest die Node-ID vor dem Menü}
  DB_PORT=3306 DB_NAME=fleet DB_USER=fleet
  HIDDEN_KEYS=' FLEET_TOTP_SECRET FLEET_ALERTS_SECRET DB_PASSWORD_SECRET '
  FIXED_KEYS=' FLEET_NODE_ID '
  FIXED_NOTE='Die Node-ID wird von setup.sh automatisch vom lokalen Manager übernommen und lässt sich hier nicht ändern.'
  for key in "${ALL_KEYS[@]}"; do
    [[ "$HIDDEN_KEYS" == *" $key "* ]] || keys+=("$key")
  done
  while :; do
    main_items
    ITEMS+=(INSTALL 'Jetzt installieren')
    if ! menu_pick 'Erstinstallation' 'Bereich wählen oder suchen. Angelegt wird erst beim Installieren.' "${ITEMS[@]}"; then
      ! confirm_discard || fail 'Einrichtung abgebrochen; nichts geändert.'
      continue
    fi
    if [[ "$MENU_SEL" != INSTALL ]]; then
      open_main_entry "$MENU_SEL"
      continue
    fi
    problems=$(for key in "${keys[@]}"; do field_ok "$key" "${!key-}" || echo "$(field_name "$key"): $FIELD_ERR"; done)
    [[ -n "$problems" ]] || problems=$(setup_problems)
    if [[ -n "$problems" ]]; then
      ui_msg 'Installation noch nicht möglich' "$problems"
      continue
    fi
    # MariaDB is the standard: SQLite only on an explicit yes.
    [[ -n "${DB_HOST-}" ]] || ui_yesno 'Datenbank' 'Kein DB-Server eingetragen (Bereich „Datenbank und Secrets“). Statt MariaDB SQLite im Datenvolume nutzen?' SQLite Zurück || continue
    summary=$(for key in "${keys[@]}"; do
      [[ -n "${DB_HOST-}" || "$key" != DB_* ]] || continue # SQLite: no database fields
      [[ -z "${!key-}" ]] || { entry_line "$(field_name "$key")" "${!key}"; echo; }
    done)
    ui_yesno 'Jetzt installieren' "$summary

Mit diesen Werten installieren?" Installieren Zurück || continue
    # Pull and try the database before anything is created: a wrong value must
    # not lose the input.
    if menu_image=$(resolve_image "$FLEET_IMAGE_REF"); then
      ! database_checked "$menu_image" || return 0
    else
      ui_msg 'Image nicht ladbar' "$FLEET_IMAGE_REF konnte nicht geladen werden. Tag und docker login ghcr.io prüfen."
    fi
  done
}
