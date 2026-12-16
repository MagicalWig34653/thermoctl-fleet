#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Setup wizard for a production Docker Swarm: asks for (or reads) all settings of the Fleet stack, validates them,
# checks the database, writes the env file (./.env, mode 600, gitignored), creates the Swarm secrets and the data
# volume, deploys (migration first, then rollout via scripts/swarm-deploy.sh) and verifies the health endpoint.
#
# Usage: deploy/swarm/setup.sh [options]
#   --env-file FILE      env file to write and, when it exists, to read as defaults (default: ./.env)
#   --answers-file FILE  KEY=VALUE answers (same names as in the env file, plus the secret value DB_PASSWORD or
#                        DB_PASSWORD_FILE, CHECK_NETWORK, SWARM_ADVERTISE_ADDR); the file is parsed, never executed
#   --non-interactive    never prompt; take answers (file, SETUP_<KEY> env vars, existing env file, defaults)
#   --reconfigure        prompt again for every value, existing env values are the defaults
#                        (without it an existing env file is reused as is: idempotent re-run)
#   --stack NAME         stack name (default: fleet)
#   --tag TAG            image tag instead of the newest sha- tag
#   --swarm-init         non-interactive: run `docker swarm init` when no swarm is active
#   --skip-checks        skip the database connectivity check
#   --no-deploy          write env file and create secrets and volume only
#   --dry-run            no docker calls, no secrets; shows the plan and writes the env file to a temp directory
#   --yes                do not ask for the final confirmation
# Secret values are never written to the env file and never printed. Everything else (passkeys, e-mail alerts,
# proxy overlay) is changed afterwards with deploy/swarm/settings.sh.
# Still accepted with a hint: setup.sh IMAGE_REF STACK (non-interactive, does not deploy).
#
# Template: Todolino deploy/swarm/setup.sh (options, answer sources, checks, order of steps). Deviations, with reason:
#   - DB_HOST= or "-" keeps SQLite in the data volume (existing installations run on it); MariaDB is the default.
#   - creates the data volume, the TOTP key and the (empty) alert secret instead of a bootstrap token: Fleet's first
#     user is created with admin.sh (docs/SWARM.md); the volume holds uploaded files.
#   - no replicas, S3, APNs, mail, passkey and settings-key steps: Fleet runs one replica and has no such features
#     or sets them with settings.sh.
#   - the TLS proxy settings FLEET_PUBLIC_URL and FLEET_UI_TRUSTED_PROXIES instead of RP_ID/RP_ORIGIN.
#   - missing option values are explained in German (lib.sh need_value) instead of the shell's own message.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE=""
ANSWERS_FILE=""
NONINTERACTIVE=0
RECONFIGURE=0
STACK_ARG=""
TAG_ARG=""
SWARM_INIT=0
SKIP_CHECKS=0
NO_DEPLOY=0
DRY=0
YES=0
LEGACY=()

# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$SCRIPT_DIR/lib.sh"

while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) need_value setup.sh "$1" "der Pfad der Konfiguration" "${2:-}"; ENV_FILE="$2"; shift 2 ;;
    --answers-file) need_value setup.sh "$1" "der Pfad der Antwortdatei" "${2:-}"; ANSWERS_FILE="$2"; shift 2 ;;
    --non-interactive) NONINTERACTIVE=1; shift ;;
    --reconfigure) RECONFIGURE=1; shift ;;
    --stack) need_value setup.sh "$1" "der Name des Stacks" "${2:-}"; STACK_ARG="$2"; shift 2 ;;
    --tag) need_value setup.sh "$1" "der Image-Tag (z. B. sha-1234567)" "${2:-}"; TAG_ARG="$2"; shift 2 ;;
    --swarm-init) SWARM_INIT=1; shift ;;
    --skip-checks) SKIP_CHECKS=1; shift ;;
    --no-deploy) NO_DEPLOY=1; shift ;;
    --dry-run) DRY=1; shift ;;
    --yes|-y) YES=1; shift ;;
    -h|--help) awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); if ($0 ~ /^Template:/) exit; print; next } NR > 2 { exit }' "$0"; exit 0 ;;
    -*) echo "unbekannte Option: $1 (siehe --help)" >&2; exit 64 ;;
    *) LEGACY+=("$1"); shift ;;
  esac
done

START_TIME=$(date +%s)
elapsed() { local t=$(( $(date +%s) - START_TIME )); printf '%02d:%02d' $((t / 60)) $((t % 60)); }
say() { printf '[%s] %s\n' "$(elapsed)" "$*"; }
warn() { printf '[%s] WARNUNG: %s\n' "$(elapsed)" "$*" >&2; }
die() { echo "[$(elapsed)] Fehler: $*" >&2; exit 1; }
STEP=0
step() { STEP=$((STEP + 1)); printf '\n[%s] == Schritt %d: %s\n' "$(elapsed)" "$STEP" "$*"; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 wird benötigt, ist aber nicht installiert"; }
interactive() { [ "$NONINTERACTIVE" = 0 ] && [ -t 0 ]; }

# The old call: it asked nothing about the stack and did not start anything.
LEGACY_REF=""
if [ "${#LEGACY[@]}" != 0 ]; then
  [ "${#LEGACY[@]}" = 2 ] || { echo "unbekannte Option: ${LEGACY[0]} (siehe --help)" >&2; exit 64; }
  echo "Hinweis: setup.sh IMAGE_REF STACK ist der alte Aufruf; neu: setup.sh --non-interactive --stack STACK --tag TAG [--no-deploy]."
  STACK_ARG="${LEGACY[1]}"; NONINTERACTIVE=1; NO_DEPLOY=1
  if [[ "${LEGACY[0]}" =~ ^(sha-[0-9a-f]{7,40}|[0-9]+\.[0-9]+\.[0-9]+|latest)$ ]]; then TAG_ARG="${LEGACY[0]}"
  else LEGACY_REF="${LEGACY[0]}"; fi
fi
if [ "$NONINTERACTIVE" = 0 ] && [ ! -t 0 ]; then
  die "keine Terminal-Eingabe: --non-interactive mit --answers-file verwenden"
fi
if [ -n "$ENV_FILE" ]; then env_file="$ENV_FILE"; else default_env_file; ENV_FILE="$env_file"; fi

# ---------------------------------------------------------------- answer sources
# Parsed KEY=VALUE files (never sourced): answers go to A_<KEY>, the existing env file to E_<KEY>.
parse_kv() { # file prefix
  local file="$1" prefix="$2" line key val
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in ''|'#'*) continue ;; esac
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"; val="${line#*=}"
    key="${key#"${key%%[![:space:]]*}"}"; key="${key%"${key##*[![:space:]]}"}"
    [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
    case "$val" in \"*\") val="${val#\"}"; val="${val%\"}" ;; \'*\') val="${val#\'}"; val="${val%\'}" ;; esac
    printf -v "${prefix}${key}" '%s' "$val"
  done < "$file"
}
HAVE_ENV=0
# As before: the old call never rewrites an existing configuration.
[ "${#LEGACY[@]}" = 0 ] || [ ! -e "$ENV_FILE" ] || die "Konfiguration gibt es schon: $ENV_FILE. Aktualisieren mit deploy/swarm/update.sh."
if [ -f "$ENV_FILE" ]; then HAVE_ENV=1; parse_kv "$ENV_FILE" E_; fi
# A half-finished env file (aborted setup, hand copy of .env.example): what is empty or still a <PLACEHOLDER> counts
# as not answered, so the value comes from the answers, the questions or the defaults. It is named, never silent.
INCOMPLETE=()
if [ "$HAVE_ENV" = 1 ]; then
  for key in FLEET_STACK FLEET_IMAGE_TAG FLEET_NODE_ID FLEET_TOTP_SECRET FLEET_ALERTS_SECRET; do
    v="E_$key"
    # An installation from before names its image by FLEET_IMAGE_REF; update.sh takes that over.
    [ "$key" != FLEET_IMAGE_TAG ] || [ -z "${E_FLEET_IMAGE_REF-}" ] || continue
    if [ -z "${!v-}" ] || [[ "${!v}" =~ ^\<.*\>$ ]]; then INCOMPLETE+=("$key"); unset "$v"; fi
  done
  # Not core values, but gone without a word otherwise: no database line at all, an emptied address.
  MISSING=(${INCOMPLETE[@]+"${INCOMPLETE[@]}"})
  [ -n "${E_DB_HOST+x}" ] || MISSING+=("DB_HOST (Datenbank)")
  if [ -z "${E_FLEET_PUBLIC_URL-}" ]; then MISSING+=("FLEET_PUBLIC_URL (öffentliche Adresse)"); unset E_FLEET_PUBLIC_URL; fi
  if [ "${#MISSING[@]}" != 0 ]; then
    missing="$(printf ', %s' "${MISSING[@]}")"
    printf 'Die Konfiguration ist unvollständig.\nOrt: %s\nEs fehlt, ist leer oder noch ein Platzhalter: %s\n' "$ENV_FILE" "${missing#, }"
    printf 'Nächster Schritt: nichts, setup.sh fragt danach oder ergänzt es jetzt; was offen bleibt, steht am Ende in der Liste. Vorhandene Werte bleiben, die alte Datei liegt danach als %s.bak.\n' "$ENV_FILE"
  fi
fi
if [ -n "$ANSWERS_FILE" ]; then
  [ -f "$ANSWERS_FILE" ] || die "Antwortdatei nicht gefunden: $ANSWERS_FILE. Nächster Schritt: den Pfad hinter --answers-file prüfen."
  parse_kv "$ANSWERS_FILE" A_
fi
REUSE=0
if [ "$HAVE_ENV" = 1 ] && [ "$RECONFIGURE" = 0 ]; then REUSE=1; fi
# A file that still lacks its core values is a hand copy of the template or an aborted run: its empty lines are no
# decisions, so every question comes again (existing values are the proposals).
[ "${#INCOMPLETE[@]}" = 0 ] || REUSE=0
[ -z "${E_FLEET_DATABASE_SECRET-}" ] || die "Diese Installation nutzt noch das alte URL-Secret: zuerst deploy/swarm/update.sh ausführen (übernimmt sie)."

# Value precedence: answers file > SETUP_<KEY> environment > existing env file > default.
SRC=default
LV=""
lookup() { # key default -> LV (value) and SRC; not for use inside $(...)
  local k="$1" d="$2" v
  v="A_$k"; if [ -n "${!v+x}" ]; then SRC=answer; LV="${!v}"; return 0; fi
  v="SETUP_$k"; if [ -n "${!v+x}" ]; then SRC="env"; LV="${!v}"; return 0; fi
  # In an unfinished file an empty line is an unanswered template field, so the default wins over it.
  v="E_$k"; if [ -n "${!v+x}" ] && { [ -n "${!v}" ] || [ -z "$d" ] || [ "${#INCOMPLETE[@]}" = 0 ]; }; then SRC=existing; LV="${!v}"; return 0; fi
  SRC=default; LV="$d"
}
get() { lookup "$@"; printf '%s' "$LV"; } # value only (safe in $(...))
ask() { # VAR "German prompt" default validator [explanation]
  local var="$1" prompt="$2" def="$3" validator="$4" help="${5:-}" cur val src
  lookup "$var" "$def"; cur="$LV"; src="$SRC"
  if [ "$NONINTERACTIVE" = 1 ] || { [ "$REUSE" = 1 ] && [ "$src" != default ]; } || [ "$src" = answer ] || [ "$src" = env ]; then
    if "$validator" "$cur" 2>/dev/null; then printf -v "$var" '%s' "$cur"; return 0; fi
    if [ "$NONINTERACTIVE" = 1 ] || [ "$src" = answer ] || [ "$src" = env ]; then
      "$validator" "$cur" || true
      die "ungültiger oder fehlender Wert für $var ('$cur', Quelle: $src)"
    fi
  fi
  [ -z "$help" ] || printf '\n%s\n' "$help"
  while :; do
    printf '%s [%s]: ' "$prompt" "$cur"
    IFS= read -r val || die "Eingabe abgebrochen"
    val="${val:-$cur}"
    if "$validator" "$val"; then printf -v "$var" '%s' "$val"; return 0; fi
  done
}
take() { # VAR default validator: the value without a question, invalid ones stop with the name
  local var="$1"
  lookup "$var" "$2"
  "$3" "$LV" 2>/dev/null || { "$3" "$LV" || true; die "ungültiger Wert für $var ('$LV', Quelle: $SRC). Nächster Schritt: in der Antwortdatei oder $ENV_FILE korrigieren."; }
  printf -v "$var" '%s' "$LV"
}
confirm() { # prompt default(y|n) -> 0 for yes
  local prompt="$1" def="$2" a hint='[j/N]'
  [ "$def" = y ] && hint='[J/n]'
  if ! interactive; then [ "$def" = y ]; return; fi
  printf '%s %s ' "$prompt" "$hint"
  IFS= read -r a || die "Eingabe abgebrochen"
  a="${a:-$def}"
  case "$a" in y|Y|j|J|ja|Ja|yes) return 0 ;; *) return 1 ;; esac
}

# ---------------------------------------------------------------- validators
bad() { echo "  ungültig: $*" >&2; return 1; }
valid_stack() { [[ "$1" =~ ^[a-z][a-z0-9_-]{0,40}$ ]] || bad "Stack-Name: Kleinbuchstaben, Ziffern, '-', beginnt mit Buchstabe"; }
valid_tag() { [[ "$1" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || bad "Image-Tag (z. B. sha-abc1234, 0.1.0, latest)"; }
valid_port() { { [[ "$1" =~ ^[0-9]{1,5}$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; } || bad "Port 1-65535"; }
valid_public_url() { [ -z "$1" ] || [[ "$1" =~ ^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?/?$ ]] || bad "Adresse wie https://fleet.example.org (leer = später)"; }
valid_proxies() { [ -z "$1" ] || [[ "$1" =~ ^[0-9a-fA-F.:,/]+$ ]] || bad "IPs/CIDRs, durch Komma getrennt (leer = später)"; }
valid_mail_host() { [ -z "$1" ] || [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || bad "Adresse des Mailservers, ohne Port (leer = später)"; }
valid_mailbox() { [[ "$1" =~ ^[^[:space:],@]+@[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || bad "Absender: eine Mail-Adresse wie fleet@example.org"; }
valid_mail_list() {
  local a
  [ -n "$1" ] || { bad "Empfänger: mindestens eine Mail-Adresse"; return 1; }
  while IFS= read -r a; do
    [[ "$a" =~ ^[^[:space:],@]+@[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || { bad "Empfänger: Mail-Adressen, durch Komma getrennt ($a)"; return 1; }
  done < <(tr ',' '\n' <<< "$1")
}
valid_firewall_proxy() { [ -z "$1" ] || [ "$1" = lokal ] || [[ "$1" =~ ^[0-9a-fA-F.:/,]+$ ]] || bad "IP-Adresse des Proxys (mehrere mit Komma), 'lokal' oder leer (= später)"; }
valid_tls_mode() { [ "$1" = starttls ] || [ "$1" = implicit ] || bad "Verschlüsselung: starttls oder implicit"; }
valid_username() { [ -z "$1" ] || [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$ ]] || bad "Benutzername: Buchstaben, Ziffern, . _ - @ (leer = später)"; }
valid_fingerprint() { [ -z "$1" ] || [[ "$1" =~ ^sha256:[0-9a-f]{64}$ ]] || bad "Fingerabdruck: sha256: und 64 Hexzeichen in Kleinbuchstaben (leer = später)"; }
valid_dbhost() { [ -z "$1" ] || [ "$1" = - ] || valid_db_value DB_HOST "$1" || bad "$DB_ERR"; }
valid_dbhost_asked() { [ -n "$1" ] || { bad "Bitte die Adresse der MariaDB eingeben (- wählt SQLite)."; return 1; }; valid_dbhost "$1"; }
valid_dbport() { valid_db_value DB_PORT "$1" || bad "$DB_ERR"; }
valid_admin_user() { [ -z "$1" ] || valid_db_value DB_USER "$1" || bad "$DB_ERR"; }
valid_ident() { valid_db_value DB_NAME "$1" || bad "$DB_ERR"; }

# ---------------------------------------------------------------- docker helpers
docker_ok() { [ "$DRY" = 1 ] && return 1; docker "$@" >/dev/null 2>&1; }
secret_exists() { docker_ok secret inspect "$1"; }

# Returns the secret value from the answers/environment: <KEY> or <KEY>_FILE (path); empty when none.
provided_secret() {
  local key="$1" v f
  f="$(get "${key}_FILE" '')"; if [ -n "$f" ]; then [ -r "$f" ] || die "${key}_FILE nicht lesbar: $f"; tr -d '\r\n' < "$f"; return; fi
  v="A_$key"; if [ -n "${!v-}" ]; then printf '%s' "${!v}"; return; fi
  v="SETUP_$key"; if [ -n "${!v-}" ]; then printf '%s' "${!v}"; return; fi
}
# prompt_secret KEY label -> value in SECRET_VALUE (answers first, else hidden input; empty = none)
prompt_secret() {
  SECRET_VALUE="$(provided_secret "$1")"
  [ -z "$SECRET_VALUE" ] || return 0
  [ "$NONINTERACTIVE" = 0 ] || return 0
  while [ -z "$SECRET_VALUE" ]; do
    sec_read_hidden "$2" || die "Eingabe abgebrochen"
    [ -n "$SECRET_VALUE" ] || echo "  darf nicht leer sein" >&2
  done
}

# ---------------------------------------------------------------- Step 1: preflight
step "Voraussetzungen prüfen"
need curl
need openssl
[ "$DRY" = 1 ] || need docker
SWARM_CREATED=0
if [ "$DRY" = 1 ]; then
  say "Trockenlauf: keine Docker-Aufrufe (Swarm-Status, Secrets und Verbindungstests entfallen)."
else
  docker info >/dev/null 2>&1 || die "Docker-Daemon nicht erreichbar (docker info schlägt fehl)"
  swarm_state="$(docker info --format '{{.Swarm.LocalNodeState}}')"
  case "$swarm_state" in
    inactive)
      say "Docker Swarm ist auf diesem Host nicht aktiv."
      if [ "$NONINTERACTIVE" = 1 ]; then
        [ "$SWARM_INIT" = 1 ] || die "kein aktiver Swarm; mit --swarm-init erlauben oder manuell 'docker swarm init' ausführen"
      else
        confirm "'docker swarm init' jetzt ausführen (macht diesen Host zum Swarm-Manager)?" n || die "ohne Swarm kein Stack-Deploy; abgebrochen"
      fi
      adv="$(get SWARM_ADVERTISE_ADDR '')"
      if [ -z "$adv" ] && [ "$NONINTERACTIVE" = 0 ]; then
        printf 'Advertise-Adresse für den Swarm (IP oder Interface, leer = automatisch): '; IFS= read -r adv || die "Eingabe abgebrochen"
      fi
      if [ -n "$adv" ]; then docker swarm init --advertise-addr "$adv" >/dev/null; else docker swarm init >/dev/null; fi
      SWARM_CREATED=1
      say "Swarm initialisiert." ;;
  esac
fi
NODE='<NODE_ID>'
[ "$DRY" = 1 ] || NODE="$(local_node)"

# ---------------------------------------------------------------- Step 2: stack and image
step "Stack und Image"
ask FLEET_STACK "Stack-Name" "${STACK_ARG:-fleet}" valid_stack "Der Stack-Name bestimmt die Namen der Dienste (<name>_fleet, <name>_migrate)."
[ -z "$STACK_ARG" ] || FLEET_STACK="$STACK_ARG"
valid_stack "$FLEET_STACK" || die "ungültiger Stack-Name"
export FLEET_STACK
if [ "$DRY" = 0 ]; then
  if [ "$HAVE_ENV" = 0 ]; then
    problem="$(stack_problem "$FLEET_STACK")"
    [ -z "$problem" ] || die "$problem"
  elif docker_ok service inspect "${FLEET_STACK}_fleet"; then
    say "Stack '$FLEET_STACK' läuft bereits: das Skript führt ein Update (Migration + Rolling Update) aus."
  fi
fi
IMAGE_BASE="$(stack_image_base)"; [ -n "$IMAGE_BASE" ] || die "Image-Name nicht aus stack.yaml lesbar"
REPO="${IMAGE_BASE#ghcr.io/}" # used by lib.sh
export REPO
FLEET_IMAGE_TAG=""
if [ -z "$LEGACY_REF" ]; then
  tag_default="$TAG_ARG"
  if [ -z "$tag_default" ]; then
    lookup FLEET_IMAGE_TAG ''; cur="$LV"
    if [ -n "$cur" ] && { [ "$REUSE" = 1 ] || [ "$NONINTERACTIVE" = 1 ] || [ "$SRC" = answer ]; }; then
      tag_default="$cur"
    else
      say "Suche das neueste Image-Tag auf ghcr.io ..."
      found="$( (find_newest_sha_tag >&2 2>/dev/null; printf '%s' "$TAG") || true)"
      if [ -n "$found" ]; then tag_default="$found"
      else warn "neuestes Tag nicht ermittelbar (Registry nicht erreichbar?); Vorschlag: latest"; tag_default="${cur:-latest}"; fi
    fi
  fi
  # The newest checked tag is no decision: it is taken and named. Only without a proposal (registry not reachable)
  # or with --reconfigure the question comes.
  lookup FLEET_IMAGE_TAG ''
  if [ "$tag_default" != latest ] && [ -n "$tag_default" ] && [ "$RECONFIGURE" = 0 ] && { [ "$SRC" = default ] || [ -n "$TAG_ARG" ] || [ "$REUSE" = 1 ]; }; then
    FLEET_IMAGE_TAG="$tag_default"; valid_tag "$FLEET_IMAGE_TAG" || die "ungültiger Image-Tag"
    say "Image: ${IMAGE_BASE}:${FLEET_IMAGE_TAG}"
  else
    ask FLEET_IMAGE_TAG "Image-Tag (${IMAGE_BASE})" "$tag_default" valid_tag "Empfohlen: ein fest gepinntes sha-<commit>- oder Versions-Tag statt 'latest'."
  fi
  [ -z "$TAG_ARG" ] || FLEET_IMAGE_TAG="$TAG_ARG"
  [ "$FLEET_IMAGE_TAG" != latest ] || warn "'latest' folgt jedem Push auf main; für Produktion ein festes Tag wählen."
fi

# ---------------------------------------------------------------- Step 3: address and port
step "Öffentliche Adresse und Port"
ask FLEET_PUBLIC_URL "Öffentliche HTTPS-Adresse (leer = später)" "" valid_public_url "Der TLS-Reverse-Proxy ist extern und leitet an PUBLISHED_PORT weiter."
# The pin base stations hold for the public certificate. Offered from what the address serves now, but only
# when somebody is there to confirm it; without a terminal only an answer or the existing value counts.
lookup FLEET_CERT_FINGERPRINT ''; FLEET_CERT_FINGERPRINT="$LV"
if [ -n "$FLEET_PUBLIC_URL" ] && [ -z "$FLEET_CERT_FINGERPRINT" ] && interactive && [ "$DRY" = 0 ]; then
  say "Lese das Zertifikat von $FLEET_PUBLIC_URL ..."
  proposal="$(cert_fingerprint_of "$FLEET_PUBLIC_URL")"
  if [ -n "$proposal" ]; then
    printf '\nBasisstationen prüfen Fleet am Fingerabdruck dieses Zertifikats.\n'
    while :; do
      printf 'Fingerabdruck des Zertifikats (leer = später) [%s]: ' "$proposal"
      IFS= read -r FLEET_CERT_FINGERPRINT || die "Eingabe abgebrochen"
      FLEET_CERT_FINGERPRINT="${FLEET_CERT_FINGERPRINT:-$proposal}"
      valid_fingerprint "$FLEET_CERT_FINGERPRINT" && break
    done
  else
    warn "Von $FLEET_PUBLIC_URL war kein Zertifikat zu lesen (Reverse Proxy schon eingerichtet?)."
  fi
fi
valid_fingerprint "$FLEET_CERT_FINGERPRINT" || die "ungültiger FLEET_CERT_FINGERPRINT"
if [ -n "$FLEET_PUBLIC_URL" ] && [ -z "$FLEET_CERT_FINGERPRINT" ]; then
  warn "Ohne Fingerabdruck des Zertifikats gibt es keine Registrierungsdateien für Basisstationen. Nachtragen: deploy/swarm/settings.sh (Adresse und Proxy)."
fi
# From Fleet's side every request over the published port comes from the ingress network: that subnet is the proxy
# address. It is read from Docker, nobody has to look it up.
lookup FLEET_UI_TRUSTED_PROXIES ''; FLEET_UI_TRUSTED_PROXIES="$LV"
if [ -z "$FLEET_UI_TRUSTED_PROXIES" ] && [ "$SRC" = default ] && [ "$DRY" = 0 ]; then
  FLEET_UI_TRUSTED_PROXIES="$(ingress_subnet)"
  if [ -n "$FLEET_UI_TRUSTED_PROXIES" ]; then
    say "Proxy-Adresse: das ingress-Subnetz $FLEET_UI_TRUSTED_PROXIES von Docker (so sieht Fleet Anfragen über den Port)."
  else
    warn "Das ingress-Subnetz war nicht lesbar. Nachtragen: deploy/swarm/settings.sh (Adresse und Proxy)."
  fi
fi
valid_proxies "$FLEET_UI_TRUSTED_PROXIES" || die "ungültige Proxy-Adresse in FLEET_UI_TRUSTED_PROXIES"
# The port is no decision either: 28000 unless an answer or the existing file says otherwise.
lookup PUBLISHED_PORT 28000; PUBLISHED_PORT="${LV:-28000}"
valid_port "$PUBLISHED_PORT" || die "ungültiger PUBLISHED_PORT"
say "Port $PUBLISHED_PORT auf jedem Swarm-Knoten. Dieser Port gehört nur dem Reverse Proxy: Firewall und Proxy beschreibt docs/PROXY.md, am Ende prüft die Liste, was noch fehlt."

# Alarm mail and passkeys. The mail server's login is a secret and stays out of the env file (settings.sh).
step "Alarme und Passkeys"
ask FLEET_ALERT_SMTP_HOST "Mailserver für Alarm-Mails (leer = später)" "" valid_mail_host \
  "Fleet meldet, wenn sich eine Wohnung nicht mehr meldet. Ohne Mailserver geht kein Alarm hinaus."
# shellcheck disable=SC2034 # PORT and FROM are read through ${!key} when the env file is written
FLEET_ALERT_SMTP_PORT=""
# shellcheck disable=SC2034
FLEET_ALERT_SMTP_FROM=""
FLEET_ALERT_SMTP_TO=""; FLEET_ALERT_SMTP_TLS_MODE=""
if [ -n "$FLEET_ALERT_SMTP_HOST" ]; then
  ask FLEET_ALERT_SMTP_TLS_MODE "Verschlüsselung (starttls oder implicit)" starttls valid_tls_mode
  default_smtp_port=587; [ "$FLEET_ALERT_SMTP_TLS_MODE" != implicit ] || default_smtp_port=465
  ask FLEET_ALERT_SMTP_PORT "Port des Mailservers" "$default_smtp_port" valid_port
  ask FLEET_ALERT_SMTP_FROM "Absender der Alarm-Mails" "" valid_mailbox
  ask FLEET_ALERT_SMTP_TO "Empfänger der Alarm-Mails (mehrere mit Komma)" "" valid_mail_list
  say "Alarme gehen per Mail an $FLEET_ALERT_SMTP_TO. Anmeldung am Mailserver ändern: deploy/swarm/settings.sh --secret FLEET_ALERTS."
else
  warn "Alarme gehen noch nirgends hin. Später einrichten: deploy/swarm/settings.sh (Alarme)."
fi
# Passkeys follow from the public address; a value set by hand stays.
passkey_default() { # KEY value-if-public-address
  lookup "$1" ''
  if [ -n "$LV" ] || [ -z "$FLEET_PUBLIC_URL" ]; then printf -v "$1" '%s' "$LV"; else printf -v "$1" '%s' "$2"; fi
}
public_base="${FLEET_PUBLIC_URL%/}"; public_host="${public_base#https://}"; public_host="${public_host%%:*}"
passkey_default FLEET_WEBAUTHN_ORIGIN "$public_base"
passkey_default FLEET_WEBAUTHN_RP_ID "$public_host"
passkey_default FLEET_WEBAUTHN_RP_NAME Fleet
[ -z "$FLEET_PUBLIC_URL" ] || say "Passkeys: Adresse $FLEET_WEBAUTHN_ORIGIN, Domain $FLEET_WEBAUTHN_RP_ID."

# ---------------------------------------------------------------- Step 4: external MariaDB
step "Externe MariaDB"
# MariaDB is the standard: SQLite only when asked for (DB_HOST= or "-"), or when an existing installation has it.
lookup DB_HOST ''
db_validator=valid_dbhost
# A file without any DB_HOST line is no answer either, unless the data volume proves an installation on SQLite.
if { [ "$SRC" = default ] || { [ "${#INCOMPLETE[@]}" != 0 ] && [ -z "$LV" ]; }; } && { [ "$HAVE_ENV" = 0 ] || [ "${#INCOMPLETE[@]}" != 0 ] || { ! grep -Eq '^DB_HOST=' "$ENV_FILE" && ! docker_ok volume inspect "${FLEET_STACK}_data"; }; }; then
  if [ "$NONINTERACTIVE" = 1 ]; then
    [ "$HAVE_ENV" = 0 ] || die "In der Konfiguration fehlt DB_HOST: die Adresse der MariaDB.
Ort: $ENV_FILE
Nächster Schritt: DB_HOST in die Antwortdatei oder als SETUP_DB_HOST angeben und setup.sh wiederholen; DB_HOST= wählt SQLite im Volume."
    die "MariaDB ist der Standard: DB_HOST angeben (Antwortdatei oder SETUP_DB_HOST); DB_HOST= wählt SQLite."
  fi
  db_validator=valid_dbhost_asked
fi
ask DB_HOST "MariaDB-Server (Hostname oder IP; - = SQLite im Volume)" "" "$db_validator" \
  "Adresse, wie der Container den Server erreicht (nicht localhost)."
[ "$DB_HOST" != - ] || DB_HOST=""
DB_PORT=3306; DB_NAME=fleet; DB_USER=fleet; DB_PASSWORD_SECRET=""; DB_ADMIN_USER=""
if [ -n "$DB_HOST" ]; then
  # Port, database name, user and secret name are no decisions: the defaults (or the existing file, the answers file,
  # SETUP_<KEY>) apply without a question and are named in the summary.
  take DB_PORT 3306 valid_dbport
  take DB_NAME fleet valid_ident
  take DB_USER fleet valid_ident
  take DB_PASSWORD_SECRET "$(db_secret_default "$FLEET_STACK")" valid_ident
  # Database and user are created here when the MariaDB administrator is named; without one they must exist.
  if [ "$DRY" = 0 ] && ! secret_exists "$DB_PASSWORD_SECRET" && [ -z "$(provided_secret DB_PASSWORD)" ]; then
    ask DB_ADMIN_USER "MariaDB-Administrator, der Datenbank und Benutzer anlegt (leer = beides gibt es schon)" "" valid_admin_user \
      "Das Passwort des Administrators wird nur dafür benutzt und nirgends gespeichert. Das Passwort des neuen Benutzers würfelt das Skript selbst und legt es als Swarm-Secret ab."
  fi
fi

# ---------------------------------------------------------------- Step 5: secrets
CHECK_NETWORK="$(get CHECK_NETWORK '')"
lookup FLEET_TOTP_SECRET ''; FLEET_TOTP_SECRET="${LV:-${FLEET_STACK}_totp_v1}"
lookup FLEET_ALERTS_SECRET ''; FLEET_ALERTS_SECRET="${LV:-${FLEET_STACK}_alerts_v1}"
dbpass=""; create_db_secret=0
if [ -n "$DB_HOST" ] && [ "$DRY" = 0 ]; then
  step "Datenbank-Zugang"
  if secret_exists "$DB_PASSWORD_SECRET"; then
    say "Secret '$DB_PASSWORD_SECRET' (Datenbank-Passwort) existiert bereits und bleibt unverändert."
    dbpass="$(provided_secret DB_PASSWORD)"
  elif [ -n "$DB_ADMIN_USER" ]; then
    prompt_secret DB_ADMIN_PASSWORD "Passwort von MariaDB-Administrator '$DB_ADMIN_USER'"
    [ -n "$SECRET_VALUE" ] || die "kein Wert für DB_ADMIN_PASSWORD angegeben (DB_ADMIN_PASSWORD oder DB_ADMIN_PASSWORD_FILE in der Antwortdatei)"
    admin_pass="$SECRET_VALUE"; SECRET_VALUE=""
    dbpass="$(openssl rand -hex 24)"
    say "Lege Datenbank '$DB_NAME' und Benutzer '$DB_USER' auf $DB_HOST an ..."
    database_provision "$admin_pass" "$dbpass" ||
      die "Datenbank oder Benutzer konnten nicht angelegt werden (Adresse, Administrator-Passwort und seine Rechte prüfen; mit CHECK_NETWORK in der Antwortdatei ein Docker-Netz wählen, das den Server erreicht)."
    admin_pass=""; create_db_secret=1
    say "Datenbank und Benutzer sind angelegt; das Passwort des Benutzers kennt nur das Swarm-Secret '$DB_PASSWORD_SECRET'."
  else
    prompt_secret DB_PASSWORD "Datenbank-Passwort für Secret '$DB_PASSWORD_SECRET'"
    [ -n "$SECRET_VALUE" ] || die "kein Wert für DB_PASSWORD angegeben (DB_PASSWORD oder DB_PASSWORD_FILE in der Antwortdatei)"
    dbpass="$SECRET_VALUE"; create_db_secret=1; SECRET_VALUE=""
  fi
fi

# The mail login and the webhook addresses go into the alert secret, never into the env file. Only a secret that does
# not exist yet is filled here; later changes: settings.sh --secret FLEET_ALERTS.
ALERTS_BODY=""
if [ "$DRY" = 0 ] && ! secret_exists "$FLEET_ALERTS_SECRET"; then
  smtp_user="$(provided_secret FLEET_ALERT_SMTP_USER)"
  smtp_pw="$(provided_secret FLEET_ALERT_SMTP_PASSWORD)"
  webhooks="$(provided_secret FLEET_ALERT_WEBHOOK_URLS)"
  if [ -z "$smtp_user$smtp_pw$webhooks" ] && [ -n "$FLEET_ALERT_SMTP_HOST" ] && interactive; then
    step "Zugang zum Mailserver"
    alerts_ask || die "Eingabe abgebrochen"
  else
    alerts_body "$smtp_user" "$smtp_pw" "$webhooks"
  fi
  smtp_pw=""; webhooks=""
fi

# ---------------------------------------------------------------- Step 6: connectivity check
if [ -z "$DB_HOST" ]; then :
elif [ "$SKIP_CHECKS" = 1 ] || [ "$DRY" = 1 ]; then
  step "Verbindungsprüfung"
  say "übersprungen ($([ "$DRY" = 1 ] && echo Trockenlauf || echo --skip-checks))."
elif [ -z "$dbpass" ]; then
  say "Datenbank: Passwort liegt nur im vorhandenen Secret vor, Anmeldetest übersprungen."
else
  step "Verbindungsprüfung"
  say "Datenbank: mariadb:12.3 Wegwerf-Container, 'select 1' gegen ${DB_HOST}:${DB_PORT}/${DB_NAME} ..."
  if database_check "$dbpass"; then say "Datenbank erreichbar, Anmeldung erfolgreich."
  else
    warn "Datenbank nicht erreichbar oder Anmeldung fehlgeschlagen (Host, Port, Benutzer, Passwort, Datenbank, Firewall)."
    [ "$NONINTERACTIVE" = 0 ] || die "Verbindungsprüfung fehlgeschlagen (mit --skip-checks überspringbar)"
    confirm "Trotzdem fortfahren?" n || die "abgebrochen"
  fi
fi

# ---------------------------------------------------------------- Step 7: summary and confirmation
step "Zusammenfassung"
cat <<SUMMARY
  Stack:      $FLEET_STACK
  Image:      ${LEGACY_REF:-$IMAGE_BASE:$FLEET_IMAGE_TAG}
  Adresse:    ${FLEET_PUBLIC_URL:-(noch keine)}
  Port:       $PUBLISHED_PORT (alle Swarm-Knoten)
  Alarme:     $([ -n "$FLEET_ALERT_SMTP_HOST" ] && echo "Mail an $FLEET_ALERT_SMTP_TO" || echo 'noch nirgends hin (Webhooks: deploy/swarm/settings.sh --secret FLEET_ALERTS)')
  Datenbank:  $([ -n "$DB_HOST" ] && echo "MariaDB $DB_USER@$DB_HOST:$DB_PORT/$DB_NAME" || echo "SQLite im Volume ${FLEET_STACK}_data")
  Env-Datei:  $ENV_FILE
SUMMARY
if [ "$DRY" = 0 ] && [ "$YES" = 0 ] && interactive; then
  confirm "So anlegen$([ "$NO_DEPLOY" = 1 ] || echo ' und starten')?" y || die "abgebrochen; nichts angelegt"
fi

# ---------------------------------------------------------------- Step 8: env file
step "Env-Datei schreiben"
FLEET_NODE_ID="$NODE"
if [ "$HAVE_ENV" = 1 ] && [ -n "${E_FLEET_NODE_ID-}" ] && [ "$DRY" = 0 ]; then
  [ "$E_FLEET_NODE_ID" = "$NODE" ] || die "Die Daten liegen auf dem Manager $E_FLEET_NODE_ID, dieser ist $NODE."
fi
# Only the swarm block of the root template (.env.example, "# --- swarm ---").
template=$(awk '/^# --- swarm ---$/ { on = 1; next } /^# --- / { on = 0 } on' "$project_dir/.env.example")
[ -n "$template" ] || die "Swarm-Block fehlt in $project_dir/.env.example."
TARGET="$ENV_FILE"
if [ "$DRY" = 1 ]; then TARGET="$(mktemp -d)/env"; fi
tmp="$(umask 077; mktemp "$TARGET.XXXXXX")"
trap 'rm -f -- "$tmp"' EXIT
written=" "
# What this script itself sets. The template keeps those that nobody has to fix before the first start as comments;
# with a value they become a line.
MANAGED=" FLEET_STACK FLEET_IMAGE_TAG FLEET_NODE_ID FLEET_TOTP_SECRET FLEET_ALERTS_SECRET PUBLISHED_PORT FLEET_PUBLIC_URL FLEET_CERT_FINGERPRINT FLEET_UI_TRUSTED_PROXIES FLEET_WEBAUTHN_ORIGIN FLEET_WEBAUTHN_RP_ID FLEET_WEBAUTHN_RP_NAME FLEET_ALERT_SMTP_HOST FLEET_ALERT_SMTP_PORT FLEET_ALERT_SMTP_FROM FLEET_ALERT_SMTP_TO FLEET_ALERT_SMTP_TLS_MODE DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD_SECRET "
while IFS= read -r line; do
  case "$line" in
    '# '[A-Z]*=*)
      key="${line#\# }"; key="${key%%=*}"
      case "$MANAGED" in *" $key "*) [ -z "${!key}" ] || line="${line#\# }" ;; esac ;;
  esac
  case "$line" in
    ''|'#'*) printf '%s\n' "$line" ;;
    *=*)
      key="${line%%=*}"; written="$written$key "
      case "$MANAGED" in
        *" $key "*) printf '%s=%s\n' "$key" "${!key}" ;;
        *) printf '%s=%s\n' "$key" "$(get "$key" "${line#*=}")" ;;
      esac ;;
    *) printf '%s\n' "$line" ;;
  esac
done <<< "$template" > "$tmp"
if [ -n "$LEGACY_REF" ]; then printf 'FLEET_IMAGE_REF=%s\n' "$LEGACY_REF" >> "$tmp"; fi
# Keys of the existing file that the template does not know stay.
if [ "$HAVE_ENV" = 1 ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    key="${line%%=*}"
    case "$written" in *" $key "*) ;; *) [ "$key" = FLEET_IMAGE_REF ] || printf '%s\n' "$line" >> "$tmp" ;; esac
  done < "$ENV_FILE"
  cp -p -- "$ENV_FILE" "$ENV_FILE.bak"
fi
mv -- "$tmp" "$TARGET"
chmod 600 "$TARGET"
say "Konfiguration geschrieben: $TARGET"
[ "$HAVE_ENV" = 0 ] || say "Die alte Datei liegt als $TARGET.bak."

if [ "$DRY" = 1 ]; then
  echo "Trockenlauf, es würde ausgeführt:"
  [ -z "$DB_HOST" ] || echo "  docker secret create $DB_PASSWORD_SECRET -   (Wert nicht angezeigt)"
  echo "  docker secret create $FLEET_TOTP_SECRET -  und  $FLEET_ALERTS_SECRET -"
  echo "  docker volume create ${FLEET_STACK}_data"
  echo "  scripts/swarm-deploy.sh   (Migration, danach Rollout)"
  say "Trockenlauf beendet; es wurden keine Docker-Aufrufe ausgeführt."
  exit 0
fi

# ---------------------------------------------------------------- Step 9: secrets and volume
step "Secrets und Volume anlegen"
if [ "$create_db_secret" = 1 ]; then
  printf '%s' "$dbpass" | docker secret create "$DB_PASSWORD_SECRET" - >/dev/null
  say "Secret '$DB_PASSWORD_SECRET' angelegt."
fi
dbpass=""
if ! secret_exists "$FLEET_TOTP_SECRET"; then
  sec_random_key | docker secret create "$FLEET_TOTP_SECRET" - >/dev/null
  say "Secret '$FLEET_TOTP_SECRET' (TOTP-Schlüssel) angelegt."
fi
if ! secret_exists "$FLEET_ALERTS_SECRET"; then
  printf '%s' "$ALERTS_BODY" | docker secret create "$FLEET_ALERTS_SECRET" - >/dev/null
  say "Secret '$FLEET_ALERTS_SECRET' (Benachrichtigungen) angelegt."
fi
PINNED="$(resolve_image "${LEGACY_REF:-$FLEET_IMAGE_TAG}")" || die "Image nicht verfügbar."
docker volume create "${FLEET_STACK}_data" >/dev/null
docker run --rm --pull never --network none --user 0:0 \
  --mount "type=volume,source=${FLEET_STACK}_data,target=/data" --entrypoint sh "$PINNED" \
  -ec 'chown 10001:10001 /data; chmod 0700 /data'

if [ "$NO_DEPLOY" = 1 ]; then
  start="--tag $FLEET_IMAGE_TAG --force"
  [ -z "$LEGACY_REF" ] || start="'$LEGACY_REF'" # the old call form takes a reference
  say "--no-deploy: Env-Datei, Secrets und Volume sind bereit. Starten mit: deploy/swarm/update.sh --env-file $ENV_FILE $start"
  exit 0
fi

# ---------------------------------------------------------------- Step 10: deploy
step "Deploy (Migration, dann Rollout)"
REV_FILE="$(mktemp)"
FLEET_SWARM_ENV="$ENV_FILE" FLEET_IMAGE="$PINNED" STACK="$FLEET_STACK" FLEET_ROLLOUT_REV_FILE="$REV_FILE" \
  "$project_dir/scripts/swarm-deploy.sh"
step "Rollout abwarten"
service="${FLEET_STACK}_fleet"
revision="$(cat "$REV_FILE")"; rm -f "$REV_FILE"
wait_for_rollout "$service" 600 "$revision"
say "$service: gesund mit $(service_image)."

# ---------------------------------------------------------------- Step 11: verify
step "Prüfung: Health"
checked=0; public_ok=0
for base in ${FLEET_PUBLIC_URL:+"${FLEET_PUBLIC_URL%/}"} "http://127.0.0.1:${PUBLISHED_PORT}"; do
  if [ "$(curl -sS -m 5 -o /dev/null -w '%{http_code}' "$base/healthz" 2>/dev/null || true)" = 200 ]; then
    say "GET $base/healthz -> 200"; checked=1
    [ -z "$FLEET_PUBLIC_URL" ] || [ "$base" != "${FLEET_PUBLIC_URL%/}" ] || public_ok=1
    [ "$base" != "http://127.0.0.1:${PUBLISHED_PORT}" ] || [ -z "$FLEET_PUBLIC_URL" ] ||
      warn "über die öffentliche Adresse nicht erreichbar: DNS, TLS und Reverse Proxy prüfen."
    break
  fi
  warn "GET $base/healthz nicht erfolgreich"
done
[ "$checked" = 1 ] || warn "Von außen selbst prüfen; der Container ist gesund."

# ---------------------------------------------------------------- Step 12: firewall
step "Firewall: Port $PUBLISHED_PORT nur für den Reverse Proxy"
firewall="$SCRIPT_DIR/firewall.sh"
firewall_command="deploy/swarm/firewall.sh apply --proxy <Adresse-des-Proxys> --port $PUBLISHED_PORT"
firewall_proxy="$("$firewall" proxy)" # a rule from an earlier run is kept without asking again
firewall_set=0; outside_ok=0; firewall_unsure=0
server_address="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{ for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1) }' || true)"
server_address="${server_address:-<Adresse-dieses-Servers>}"
outside_command="curl -m 5 http://$server_address:$PUBLISHED_PORT/healthz"
if lookup FIREWALL_PROXY "" && [ "$SRC" = default ] && [ -n "$firewall_proxy" ]; then
  FIREWALL_PROXY="$firewall_proxy"; firewall_confirmed=1
else
  firewall_confirmed=0
  ask FIREWALL_PROXY "IP-Adresse des Reverse Proxy (lokal = läuft auf diesem Rechner, leer = später)" "" \
    valid_firewall_proxy "Der Port spricht unverschlüsselt. Die Firewall lässt dann nur den Proxy und diesen Rechner durch; SSH und alle anderen Ports bleiben, wie sie sind."
fi
# No new rule was set: one from an earlier run stays in force, and the list at the end has to say so.
no_new_rule() { # what happened, what is true without an earlier rule
  if [ -z "$firewall_proxy" ]; then
    warn "$2 Nachholen: $firewall_command"
  elif "$firewall" status >/dev/null 2>&1; then
    FIREWALL_PROXY="$firewall_proxy"; firewall_set=1
    warn "$1 Die bisherige Regel ($firewall_proxy) bleibt in Kraft."
  else
    firewall_unsure=1
    warn "$1 Die frühere Regel ließ sich nicht als aktiv bestätigen. Prüfen: deploy/swarm/firewall.sh status"
  fi
}
if [ -z "$FIREWALL_PROXY" ]; then
  no_new_rule "Keine neue Proxy-Adresse angegeben." "Port $PUBLISHED_PORT bleibt für alle offen."
elif [ "$firewall_confirmed" = 0 ] && ! confirm "Firewall-Regel jetzt setzen (Port $PUBLISHED_PORT nur für $FIREWALL_PROXY)?" y; then
  no_new_rule "Die neue Regel wurde nicht gesetzt." "Keine Regel gesetzt."
elif ! "$firewall" apply --proxy "$FIREWALL_PROXY" --port "$PUBLISHED_PORT"; then
  no_new_rule "Die neue Regel ließ sich nicht setzen (Meldung darüber)." "Die Firewall-Regel ließ sich nicht setzen (Meldung darüber)."
elif [ "$public_ok" = 1 ] &&
    [ "$(curl -sS -m 10 -o /dev/null -w '%{http_code}' "${FLEET_PUBLIC_URL%/}/healthz" 2>/dev/null || true)" != 200 ]; then
  # it answered before the rule and no longer does: the address is not the proxy's
  public_ok=1
  shut_out="Mit der Regel war ${FLEET_PUBLIC_URL%/} nicht mehr erreichbar: $FIREWALL_PROXY ist nicht die Adresse, mit der der Proxy hier ankommt."
  if [ -z "$firewall_proxy" ]; then
    "$firewall" remove || true
    warn "$shut_out Regel wieder entfernt."
  # A rule from an earlier run is never removed: that would open the port.
  elif [ "$firewall_proxy" = "$FIREWALL_PROXY" ]; then
    firewall_set=1
    warn "${FLEET_PUBLIC_URL%/} antwortet gerade nicht. Die bisherige Regel ($firewall_proxy) bleibt; später prüfen."
  elif "$firewall" apply --proxy "$firewall_proxy" --port "$PUBLISHED_PORT"; then
    FIREWALL_PROXY="$firewall_proxy"; firewall_set=1
    warn "$shut_out Die bisherige Regel ($firewall_proxy) gilt wieder."
  else
    firewall_set=1
    warn "$shut_out Die bisherige Regel ließ sich nicht wiederherstellen: deploy/swarm/firewall.sh apply --proxy $firewall_proxy --port $PUBLISHED_PORT"
  fi
else
  firewall_set=1
  if interactive; then
    before="$("$firewall" dropped || echo 0)"
    printf '\nJetzt von außen prüfen: auf einem anderen Rechner im Netz (nicht dem Proxy) ausführen:\n  %s\nEs muss mit einer Zeitüberschreitung scheitern. Danach hier Enter drücken (s = später): ' "$outside_command"
    IFS= read -r answer || answer=s
    if [ "$answer" != s ]; then
      after="$("$firewall" dropped || echo 0)"
      if [ "$after" -gt "$before" ]; then
        outside_ok=1; say "Die Firewall hat den Versuch abgewiesen ($((after - before)) Pakete)."
      else
        warn "Es kam kein Versuch an, den die Regel abgewiesen hat. Kam '{\"status\":\"ok\"}' zurück, ist der Port noch offen (Adresse der Regel prüfen)."
      fi
    fi
  fi
fi

# ---------------------------------------------------------------- Step 13: first account
step "Erster Zugang"
create_command="deploy/swarm/admin.sh exec python -m fleet.admin create-user NAME"
first_account_pending=0
users="$(FLEET_SWARM_ENV="$ENV_FILE" "$SCRIPT_DIR/admin.sh" exec python -m fleet.admin count-users 2>/dev/null | tr -dc '0-9' || true)"
if [ -z "$users" ]; then
  warn "Konten nicht prüfbar. Falls noch keins existiert: $create_command"
elif [ "$users" != 0 ]; then
  say "Es gibt schon $users $([ "$users" = 1 ] && echo Konto || echo Konten); kein weiteres nötig."
else
  say "Es gibt noch kein Konto."
  if interactive; then
    ask FIRST_ADMIN "Benutzername des ersten Administrators (leer = später)" "" valid_username \
      "Passwort und Authenticator-Schlüssel legt das Skript gleich mit Ihnen fest; das Passwort tippen Sie selbst ein."
    if [ -n "$FIRST_ADMIN" ]; then
      FLEET_SWARM_ENV="$ENV_FILE" "$SCRIPT_DIR/admin.sh" exec python -m fleet.admin create-user "$FIRST_ADMIN" ||
        warn "Das Konto wurde nicht angelegt. Nachholen: $create_command"
    else first_account_pending=1; fi
  else first_account_pending=1; fi
fi

echo
echo "Was jetzt noch fehlt"
item() { # x|space text
  printf '  [%s] %s\n' "$1" "$2"
}
item x "Fleet läuft ($service, gesund)."
if [ -n "$FLEET_PUBLIC_URL" ] && [ "$public_ok" = 1 ]; then
  item x "Über ${FLEET_PUBLIC_URL%/} erreichbar (healthz ok)."
elif [ -n "$FLEET_PUBLIC_URL" ]; then
  item ' ' "Über ${FLEET_PUBLIC_URL%/} erreichbar: noch nicht. Reverse Proxy einrichten (Zoraxy, nginx, Caddy: docs/PROXY.md), dann deploy/swarm/healthcheck.sh."
else
  item ' ' "Öffentliche HTTPS-Adresse festlegen und den Reverse Proxy darauf einrichten (docs/PROXY.md); Adresse eintragen mit deploy/swarm/settings.sh."
fi
if [ "$firewall_set" = 1 ]; then
  item x "Port $PUBLISHED_PORT: die Firewall lässt nur den Reverse Proxy ($FIREWALL_PROXY) durch."
  if [ "$outside_ok" = 1 ]; then item x "Von außen geprüft: ein Zugriff von einem anderen Rechner wurde abgewiesen."
  else item ' ' "Von außen noch nicht geprüft. Auf einem anderen Rechner im Netz: $outside_command - das muss scheitern; danach zeigt deploy/swarm/firewall.sh status die abgewiesenen Pakete."; fi
else
  if [ "$firewall_unsure" = 1 ]; then item ' ' "Port $PUBLISHED_PORT: frühere Regel nicht als aktiv bestätigt. Prüfen: deploy/swarm/firewall.sh status; neu setzen: $firewall_command"
  else item ' ' "Port $PUBLISHED_PORT ist noch für alle offen: $firewall_command"; fi
fi
[ "$(docker node ls -q 2>/dev/null | wc -l)" -le 1 ] ||
  item ' ' "Weitere Swarm-Knoten: dort ebenfalls $firewall_command (Port und Regel gelten je Rechner)."
if [ -n "$FLEET_CERT_FINGERPRINT" ] && [ -n "$FLEET_PUBLIC_URL" ]; then item x "Zertifikat-Fingerabdruck für die Basisstationen ist hinterlegt."
else item ' ' "Zertifikat-Fingerabdruck eintragen, sobald der Proxy mit seinem Zertifikat antwortet (deploy/swarm/settings.sh); ohne ihn gibt es keine Registrierungsdateien."; fi
if [ "$first_account_pending" = 0 ]; then item x "Es gibt ein Konto zum Anmelden."
else item ' ' "Ersten Benutzer anlegen: $create_command"; fi
if [ -n "$FLEET_ALERT_SMTP_HOST" ]; then item x "Alarm-Mail geht an $FLEET_ALERT_SMTP_TO (Mailserver-Anmeldung ändern: deploy/swarm/settings.sh --secret FLEET_ALERTS)."
else item ' ' "Alarm-Mail einrichten: deploy/swarm/settings.sh (Alarme). Bis dahin geht kein Alarm hinaus."; fi
if [ -n "$DB_HOST" ]; then
  item ' ' "Sicherung einrichten: die Datenbank mit mariadb-dump --single-transaction sichern, dazu die Schlüssel (admin.sh exec cat /run/secrets/fleet_totp_key und fleet_alerts) und das Datenvolumen (docs/SWARM.md, Abschnitt Update und Rollback)."
else
  item ' ' "Sicherung einrichten: ./deploy/swarm/admin.sh backup <Zieldatei>, dazu die Schlüssel (admin.sh exec cat /run/secrets/fleet_totp_key und fleet_alerts) und das Datenvolumen (docs/SWARM.md, Abschnitt Update und Rollback)."
fi
item ' ' "Erste Wohnung anbinden: in der Oberfläche Einrichtung > Liegenschaft, Wohnung, Gerät, dann \"Vorbereiten\" (Schritt für Schritt: docs/EINRICHTUNG.md)."
echo "  Einstellungen später ändern: deploy/swarm/settings.sh   Updates: deploy/swarm/update.sh"
[ "$SWARM_CREATED" = 0 ] || echo "  Hinweis: Dieses Skript hat den Swarm initialisiert ('docker swarm leave --force' macht das rückgängig)."
say "Fertig nach $(elapsed)."
