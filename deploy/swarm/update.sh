#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Update a running Swarm stack to the newest published Fleet image: find the newest `sha-<commit>` tag on GHCR,
# show what is new since the running image, take the cross-host deployment lock (lock.sh), write the tag into the
# env file (FLEET_IMAGE_TAG), run the migration job with the new image (scripts/swarm-deploy.sh, which takes the
# lock over), then watch the rolling update and the health check.
# Deployment lock: checked before the confirmation (who holds it, since when, what to do; an orphaned lock can be
# released after typing "freigeben", never with --yes) and taken after it. If swarm-deploy.sh fails, the env file is
# restored from its .bak copy. Installations from before are taken over (old URL secret, FLEET_IMAGE_REF).
#
# Usage: deploy/swarm/update.sh [options]
#   --env-file FILE   stack variables (default: ./.env, else stack.env next to this script)
#   --tag TAG         use this tag (e.g. sha-6c074f7 or 0.3.0) instead of looking up the newest sha- tag
#   --stack NAME      stack name (default: FLEET_STACK from the env file)
#   --dry-run         only show what would happen (no file change, no docker calls)
#   --force           also redeploy when the tag did not change
#   --yes             do not ask for confirmation
#
# Still accepted with a hint: update.sh IMAGE_REF (deploys that image without asking).
# Back up the database first (docs/SWARM.md).
#
# Template: Todolino deploy/swarm/update.sh. Deviations, with reason:
#   - FOLLOW_TAG latest (Fleet has no edge); env file read by lib.sh instead of sourced.
#   - "what is new" comes from the pulled image (deploy/swarm/changes.sh, shared with Compose), not from a second registry
#     path; therefore not in a dry run.
#   - takeover of FLEET_DATABASE_SECRET and FLEET_IMAGE_REF, and the old call with an image reference.
#   - no pinned service.
#   - missing values are explained in German (lib.sh need_value, require_setting) instead of the shell's own message.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
STACK=""
ENV_FILE=""
TAG=""
IMAGE_ARG=""
DRY=0
FORCE=0
YES=0
WAIT_SECONDS=600
RECHECK_AFTER="${UPDATE_RECHECK_AFTER:-60}"

# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$SCRIPT_DIR/lib.sh"

usage() { awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); if ($0 ~ /^Template:/) exit; print; next } NR > 2 { exit }' "$0"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) need_value update.sh "$1" "der Pfad der Konfiguration" "${2:-}"; ENV_FILE="$2"; shift 2 ;;
    --tag) need_value update.sh "$1" "der Image-Tag (z. B. sha-1234567)" "${2:-}"; TAG="$2"; shift 2 ;;
    --stack) need_value update.sh "$1" "der Name des Stacks" "${2:-}"; STACK="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --force) FORCE=1; shift ;;
    --yes|-y) YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 64 ;;
    *)
      [ -z "$IMAGE_ARG" ] || { echo "unknown option: $1 (see --help)" >&2; exit 64; }
      IMAGE_ARG="$1"; shift ;;
  esac
done

START_TIME=$(date +%s)
elapsed() { local t=$(( $(date +%s) - START_TIME )); printf '%02d:%02d' $((t / 60)) $((t % 60)); }
say() { printf '[%s] %s\n' "$(elapsed)" "$*"; }
STEP=0; STEPS=6
step() { STEP=$((STEP + 1)); printf '\n[%s] == Step %d/%d: %s\n' "$(elapsed)" "$STEP" "$STEPS" "$*"; }
die() { echo "[$(elapsed)] Fehler: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 wird benötigt, ist aber nicht installiert."; }
need curl
[ "$DRY" = 1 ] || need docker

# shellcheck source-path=SCRIPTDIR source=changes.sh
. "$SCRIPT_DIR/changes.sh"
# shellcheck source-path=SCRIPTDIR source=lock.sh
. "$SCRIPT_DIR/lock.sh"

# The old call: a tag becomes --tag, a full reference is deployed as it is. It never asked, so it still does not.
if [ -n "$IMAGE_ARG" ]; then
  echo "Hinweis: update.sh IMAGE_REF ist der alte Aufruf; neu: update.sh --tag TAG --yes (ohne --tag: neuestes Image)."
  YES=1
  if [[ "$IMAGE_ARG" =~ ^(sha-[0-9a-f]{7,40}|[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?)$ ]]; then TAG="$IMAGE_ARG"
  else
    FORCE=1
    export FLEET_IMAGE="$IMAGE_ARG"
    ref="${IMAGE_ARG%%@*}"; case "${ref##*/}" in *:*) TAG="${ref##*:}" ;; *) TAG="" ;; esac
  fi
else
  unset FLEET_IMAGE
fi

if [ -n "$ENV_FILE" ]; then env_file="$ENV_FILE"; else default_env_file; ENV_FILE="$env_file"; fi
[ -f "$ENV_FILE" ] || missing_env_file "$ENV_FILE"

# setup.sh records the stack name as FLEET_STACK; --stack wins.
[ -n "$STACK" ] || STACK="$(env_value FLEET_STACK)"
require_setting FLEET_STACK "$STACK"
[[ "$STACK" =~ ^[a-z][a-z0-9_-]*$ ]] || die "Ungültiger Stack-Name (Kleinbuchstaben, Ziffern, _ -). Ort: FLEET_STACK in $ENV_FILE oder --stack."
read_env
export FLEET_STACK="$STACK"
check_values

IMAGE_BASE="$(stack_image_base)"
[ -n "$IMAGE_BASE" ] || die "cannot read the ghcr.io image name from stack.yaml"
REPO="${IMAGE_BASE#ghcr.io/}"
env_tag() { env_value FLEET_IMAGE_TAG; }
# Installations from before name the image in FLEET_IMAGE_REF (tag, repo:tag or digest).
CURRENT_TAG="$(env_tag)"
IMAGE_AT_START="$(env_tag)|$(env_value FLEET_IMAGE_REF)"
if [ -z "$CURRENT_TAG" ]; then
  old_ref="$(env_value FLEET_IMAGE_REF)"
  case "$old_ref" in *@*) CURRENT_TAG="" ;; *) CURRENT_TAG="${old_ref##*:}" ;; esac
fi
CURRENT_IMAGE="${IMAGE_BASE}:${CURRENT_TAG:-?}"

step "Find the newest image tag"
TAG_FROM_LOOKUP=0
if [ -n "$IMAGE_ARG" ]; then
  say "Image aus dem Aufruf: ${FLEET_IMAGE:-$TAG}"
elif [ -z "$TAG" ]; then
  find_newest_sha_tag; TAG_FROM_LOOKUP=1
else
  say "Tag aus --tag: ${TAG}"
fi

NEW_IMAGE="${FLEET_IMAGE:-${IMAGE_BASE}:${TAG}}"
echo "Stack:     ${STACK}"
echo "Env file:  ${ENV_FILE}"
echo "Current:   ${CURRENT_IMAGE}"
echo "New:       ${NEW_IMAGE}"

# Tag the service runs now (empty in a dry run or without the service).
LIVE_TAG=""
if [ "$DRY" = 0 ]; then LIVE_TAG="$(running_backend_tag "${STACK}_fleet")"; fi
[ -z "$LIVE_TAG" ] || echo "Live:      ${STACK}_fleet runs ${LIVE_TAG}"
# A URL secret from before is taken over by this run, also when the tag does not change.
[ -z "${FLEET_DATABASE_SECRET:-}" ] || FORCE=1
if [ "$TAG" = "$CURRENT_TAG" ] && [ "$FORCE" = 0 ]; then
  if [ -n "$LIVE_TAG" ] && [ "$LIVE_TAG" != "$TAG" ]; then
    echo "Die Env-Datei nennt schon ${TAG}, ${STACK}_fleet läuft aber mit ${LIVE_TAG} (z. B. nach einem abgebrochenen Update). Das Update wird ausgeführt."
  # Deviation from the template: after "docker stack rm" the env file still names the tag; without this branch
  # the run would say "nothing to do" although nothing is running.
  elif [ "$DRY" = 0 ] && ! docker service inspect "${STACK}_fleet" >/dev/null 2>&1; then
    echo "${STACK}_fleet gibt es noch nicht. Der Stack wird mit ${TAG} gestartet."
  else
    echo "Already on the newest tag. Nothing to do (use --force to redeploy anyway)."
    exit 0
  fi
elif [ "$LIVE_TAG" = "$TAG" ] && [ "$FORCE" = 0 ]; then
  echo "${STACK}_fleet läuft bereits mit ${TAG}; nichts zu tun. Die Env-Datei nennt noch ${CURRENT_TAG:-keinen Tag}."
  echo "Zum Angleichen (mit erneuter Migration und Rollout): update.sh --tag ${TAG} --force"
  exit 0
fi

# Deployment lock: an existing one is explained; an orphaned one can be released after typing "freigeben" (never with
# --yes). Returns only when the lock was released, otherwise the run ends here, before anything is changed.
handle_existing_lock() {
  local answer
  lock_report update
  if [ "$LOCK_STATE" = orphan ]; then
    if [ "$YES" = 1 ]; then
      echo "Mit --yes wird keine Sperre freigegeben. Nach Prüfung: docker config rm ${LOCK_ID} (oder update.sh ohne --yes starten)."
    else
      printf 'Verwaiste Sperre %s jetzt freigeben? Zum Freigeben „freigeben“ eintippen, alles andere bricht ab: ' "$LOCK_ID"
      read -r answer || answer=""
      if [ "$answer" = freigeben ]; then
        # Removed by id: if the lock was replaced meanwhile, the new one stays.
        docker config rm "$LOCK_ID" >/dev/null || die "Freigabe fehlgeschlagen; die Sperre wurde inzwischen ersetzt oder entfernt. update.sh neu starten."
        say "Sperre ${LOCK_ID} freigegeben."
        return 0
      fi
    fi
  fi
  echo "Aborted."
  exit 1
}
LOCK_HELD=0; LOCK_HANDED=0; TAG_WRITTEN=0; DEPLOYED=0; REV_FILE=""; IMPORT_SERVICE=""
on_exit() {
  [ -z "$IMPORT_SERVICE" ] || docker service rm "$IMPORT_SERVICE" >/dev/null 2>&1 || true
  if [ "$TAG_WRITTEN" = 1 ] && [ "$DEPLOYED" = 0 ] && [ -f "${ENV_FILE}.bak" ]; then
    cat "${ENV_FILE}.bak" > "$ENV_FILE"
    echo "[$(elapsed)] Env-Datei aus ${ENV_FILE}.bak zurückgespielt (FLEET_IMAGE_TAG=$(env_tag)); es wurde nichts ausgerollt oder das Deploy ist gescheitert." >&2
  fi
  if [ "$LOCK_HELD" = 1 ] && [ "$LOCK_HANDED" = 0 ]; then lock_release_own || true; fi
  [ -z "$REV_FILE" ] || rm -f "$REV_FILE"
}
if [ "$DRY" = 0 ]; then
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if lock_read; then handle_existing_lock; fi
  check_node
  check_override
fi

# Installations from before keep the whole database URL in one Docker secret. Docker never hands a secret back, so a
# short-lived service mounts it and Fleet's own image splits it into DB_HOST/PORT/NAME/USER and the password. ./.env
# changes only after the database accepted these values; the old secret stays.
take_over_database_url() {
  local import="${STACK}_db-import" task='' attempt parts pass key tmp
  docker secret inspect "$FLEET_DATABASE_SECRET" >/dev/null
  say "Übernehme das URL-Secret $FLEET_DATABASE_SECRET in DB_HOST, DB_PORT, DB_NAME, DB_USER und ein Passwort-Secret."
  docker service rm "$import" >/dev/null 2>&1 || true
  IMPORT_SERVICE="$import" # on_exit removes it, whatever stops this run
  docker service create --detach --quiet --name "$import" --no-resolve-image --with-registry-auth \
    --constraint "node.id==$FLEET_NODE_ID" --restart-condition none \
    --secret "source=$FLEET_DATABASE_SECRET,target=url" --entrypoint sleep "$1" 600 >/dev/null
  for (( attempt=0; attempt<45; attempt++ )); do
    task=$(docker ps --quiet --filter "label=com.docker.swarm.service.name=$import" --filter status=running)
    [[ -z "$task" ]] || break
    sleep 2
  done
  [[ -n "$task" ]] || die "Hilfsdienst $import ist nicht gestartet. Nichts geändert."

  parts=$(docker exec "$task" python -c '# url-parts
from pathlib import Path
from sqlalchemy.engine import make_url
url = make_url(Path("/run/secrets/url").read_text().strip())
extra = {k for k, v in url.query.items() if (k, v) != ("charset", "utf8mb4")}
if (url.drivername not in ("mysql+pymysql", "mariadb+pymysql") or extra
        or not (url.host and url.database and url.username and url.password)):
    raise SystemExit("Übernehmbar ist nur mysql+pymysql mit Server, Datenbank, Benutzer, Passwort "
                     "und höchstens charset=utf8mb4 (kein TLS).")
print(url.host, url.port or 3306, url.database, url.username, sep="\n")
') || die 'Das URL-Secret lässt sich nicht übernehmen. Nichts geändert.'
  { read -r DB_HOST; read -r DB_PORT; read -r DB_NAME; read -r DB_USER; } <<< "$parts"
  # The trailing x keeps $(...) from eating characters of the password.
  pass=$(docker exec "$task" python -c '# url-password
from pathlib import Path
from sqlalchemy.engine import make_url
print(make_url(Path("/run/secrets/url").read_text().strip()).password, end="x")
')
  pass=${pass%x}
  docker service rm "$import" >/dev/null; IMPORT_SERVICE=""
  for key in DB_HOST DB_PORT DB_NAME DB_USER; do
    valid_db_value "$key" "${!key}" || die "$key aus dem URL-Secret ist ungültig: $DB_ERR. Nichts geändert."
  done
  export DB_HOST DB_PORT DB_NAME DB_USER
  database_check "$pass" || die 'Mit den Werten aus dem URL-Secret ist die Datenbank nicht erreichbar. Nichts geändert.'

  export DB_PASSWORD_SECRET; DB_PASSWORD_SECRET=$(free_db_secret_name)
  printf '%s' "$pass" | docker secret create "$DB_PASSWORD_SECRET" - >/dev/null
  cp -p -- "$ENV_FILE" "$ENV_FILE.vor-db-umstellung"
  tmp=$(umask 077 && mktemp "$ENV_FILE.XXXXXX")
  {
    grep -Ev '^(FLEET_DATABASE_SECRET|DB_HOST|DB_PORT|DB_NAME|DB_USER|DB_PASSWORD_SECRET)=' "$ENV_FILE"
    printf '%s=%s\n' DB_HOST "$DB_HOST" DB_PORT "$DB_PORT" DB_NAME "$DB_NAME" DB_USER "$DB_USER" \
      DB_PASSWORD_SECRET "$DB_PASSWORD_SECRET"
  } > "$tmp"
  mv -- "$tmp" "$ENV_FILE"
  unset FLEET_DATABASE_SECRET
  say "Übernommen. Vorherige Konfiguration: $ENV_FILE.vor-db-umstellung; das alte Secret bleibt erhalten."
}

echo
if [ "$DRY" = 1 ]; then
  echo "Was ist neu: zeigt der echte Lauf aus dem geladenen Image."
  echo "Dry run: would set FLEET_IMAGE_TAG=${TAG}, run the migration job, then roll ${STACK}_fleet."
  [ -z "${FLEET_DATABASE_SECRET:-}" ] || echo "Dry run: would take over the URL secret ${FLEET_DATABASE_SECRET} into DB_* first."
  exit 0
fi
# Pull now: the change list is read from the new image, and a missing image stops before anything changes.
PINNED="$(resolve_image "$NEW_IMAGE")" || die "image not available: ${NEW_IMAGE}"
RUNNING="$(service="${STACK}_fleet" service_image 2>/dev/null || true)"
[ -z "$RUNNING" ] || show_whats_new "$PINNED" "$RUNNING" || true

step "Confirm"
ASKED_AT=$(date +%s)
if [ "$YES" = 0 ]; then
  printf 'Database backed up? Continue with the update? [y/N] '
  read -r answer || answer=""
  case "$answer" in y|Y|yes|j|J|ja) ;; *) echo "Aborted."; exit 1 ;; esac
else
  say "Bestätigung übersprungen (--yes)."
fi

step "Take the deployment lock and check again"
if ! lock_acquire update.sh "$TAG"; then
  lock_read || die "could not create the deployment lock $(lock_name): ${LOCK_ERR}"
  handle_existing_lock
  lock_acquire update.sh "$TAG" || die "could not create the deployment lock $(lock_name) after the release: ${LOCK_ERR}"
fi
LOCK_HELD=1
say "Deploy-Sperre $(lock_name) gehalten."
# Things may have changed while the confirmation waited.
[ "$(env_tag)|$(env_value FLEET_IMAGE_REF)" = "$IMAGE_AT_START" ] || die "Die Env-Datei wurde geändert; update.sh neu starten."
LIVE_NOW="$(running_backend_tag "${STACK}_fleet")"
if [ -n "$LIVE_NOW" ] && [ "$LIVE_NOW" = "$TAG" ] && [ "$LIVE_NOW" != "$LIVE_TAG" ] && [ "$FORCE" = 0 ]; then
  say "${STACK}_fleet läuft inzwischen bereits mit ${TAG} (ein anderer Deploy war schneller). Nichts geändert."
  exit 0
fi
if [ "$TAG_FROM_LOOKUP" = 1 ] && [ $(( $(date +%s) - ASKED_AT )) -ge "$RECHECK_AFTER" ]; then
  NEWEST="$(find_newest_sha_tag >/dev/null 2>&1 && printf '%s' "$TAG")" || NEWEST=""
  if [ -z "$NEWEST" ]; then say "Neuester Tag nach der Wartezeit nicht prüfbar (Registry); es bleibt bei ${TAG}."
  elif [ "$NEWEST" != "$TAG" ]; then die "Während der Bestätigung kam ein neuerer Tag: ${NEWEST} (bestätigt war ${TAG}). Nichts geändert; update.sh neu starten."
  else say "Nach der Wartezeit geprüft: ${TAG} ist weiter der neueste Tag."; fi
fi
[ -z "${FLEET_DATABASE_SECRET:-}" ] || take_over_database_url "$PINNED"

step "Write the new tag into ${ENV_FILE}"
cp -p "$ENV_FILE" "${ENV_FILE}.bak"
if [ -n "$TAG" ]; then
  TAG_WRITTEN=1
  TMP="$(umask 077; mktemp "${ENV_FILE}.XXXXXX")"
  # FLEET_IMAGE_REF from before is replaced by FLEET_IMAGE_TAG.
  awk -v tag="$TAG" '/^FLEET_IMAGE_(TAG|REF)=/ { if (!done) print "FLEET_IMAGE_TAG=" tag; done=1; next } {print} END{if(!done) print "FLEET_IMAGE_TAG=" tag}' "$ENV_FILE" > "$TMP"
  cat "$TMP" > "$ENV_FILE"; rm -f "$TMP"
  if grep -q '^FLEET_IMAGE_REF=' "${ENV_FILE}.bak"; then say "FLEET_IMAGE_REF heißt jetzt FLEET_IMAGE_TAG."; fi
  say "FLEET_IMAGE_TAG=${TAG} geschrieben (Sicherung: ${ENV_FILE}.bak)."
else
  # A digest has no tag: the env file keeps the reference, so later runs and settings.sh redeploy exactly this.
  TAG_WRITTEN=1
  TMP="$(umask 077; mktemp "${ENV_FILE}.XXXXXX")"
  awk -v ref="$FLEET_IMAGE" '/^FLEET_IMAGE_(TAG|REF)=/ { if (!done) print "FLEET_IMAGE_REF=" ref; done=1; next } {print} END{if(!done) print "FLEET_IMAGE_REF=" ref}' "$ENV_FILE" > "$TMP"
  cat "$TMP" > "$ENV_FILE"; rm -f "$TMP"
  say "FLEET_IMAGE_REF=${FLEET_IMAGE} geschrieben (Image ohne Tag; Sicherung: ${ENV_FILE}.bak)."
fi

step "Migrate and start the rolling update (scripts/swarm-deploy.sh)"
REV_FILE="$(mktemp)"
export STACK FLEET_DEPLOY_LOCK_TOKEN="$LOCK_TOKEN" FLEET_ROLLOUT_REV_FILE="$REV_FILE" FLEET_SWARM_ENV="$ENV_FILE"
export FLEET_IMAGE="$PINNED"
# swarm-deploy.sh takes the lock over (same token) and releases it, or keeps it while a migration state is uncertain.
LOCK_HANDED=1
"$project_dir/scripts/swarm-deploy.sh" || die "scripts/swarm-deploy.sh failed (exit $?)."

step "Watch the rollout and check the result"
service="${STACK}_fleet"
# A rolled back deploy keeps the .bak copy (the old tag) in force.
wait_for_rollout "$service" "$WAIT_SECONDS" "$(cat "$REV_FILE")"
DEPLOYED=1
firewall_narrow
sec_retire_run "$ENV_FILE" "$STACK" # replaced secrets go only now, after the successful rollout
say "$service: gesund mit $(service_image)."
docker service ps "$service" --filter desired-state=running --format 'table {{.Name}}\t{{.Node}}\t{{.Image}}\t{{.CurrentState}}'
if [ -n "${FLEET_PUBLIC_URL:-}" ]; then
  say "GET ${FLEET_PUBLIC_URL%/}/healthz -> $(curl -fsS -m 10 "${FLEET_PUBLIC_URL%/}/healthz" 2>&1 || echo 'not ready yet')"
else
  say "FLEET_PUBLIC_URL is not set in the env file; skipping the public check."
fi
say "Fertig nach $(elapsed)."
