#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Run from a manager. A Swarm config provides a cross-host deployment mutex.
# Template: Todolino scripts/swarm-deploy.sh: lock, migration job first, then the rollout.
# Deviations, with reason:
#   - reads ./.env itself (parsed, not sourced, see deploy/swarm/lib.sh), so update.sh and setup.sh just call it.
#   - the migration service is deployed from a copy of stack.yaml without the fleet service before every run
#     (instead of only when it is missing): it must get the current DB_*, secrets and entrypoint, while the running
#     Fleet stays untouched until the migration succeeded.
#   - the image is pinned to its digest (resolve_image); stack-file copy without the "# mariadb" lines for SQLite.
#   - no feature or placement overlays (Fleet has none), only the optional override.yaml.
set -euo pipefail
repo_root=$(cd "$(dirname "$0")/.." && pwd)
SCRIPT_DIR="$repo_root/deploy/swarm"
die() { echo "$*" >&2; exit 1; }
# shellcheck source-path=SCRIPTDIR/.. source=deploy/swarm/lib.sh
. "$SCRIPT_DIR/lib.sh"
# shellcheck source-path=SCRIPTDIR/.. source=deploy/swarm/lock.sh
. "$SCRIPT_DIR/lock.sh"
[[ -n "${env_file:-}" ]] || default_env_file
# STACK and FLEET_IMAGE_TAG from the caller (update.sh --stack/--tag) win over the file.
tag_arg=${FLEET_IMAGE_TAG:-}
image_arg=${FLEET_IMAGE:-}
read_env
check_values
# Without DB_HOST this would start such an installation on an empty SQLite database.
[[ -z "${FLEET_DATABASE_SECRET:-}" ]] || die "FLEET_DATABASE_SECRET steht noch in $env_file: zuerst deploy/swarm/update.sh ausführen, es übernimmt DB_* und das Passwort-Secret."
check_node
check_override
STACK=${STACK:-$FLEET_STACK}
[[ "$STACK" =~ ^[a-z][a-z0-9_-]*$ ]] || exit 2
export FLEET_STACK=$STACK
lock=$(lock_name)
# deploy/swarm/update.sh takes the lock before it writes the tag and hands it over with FLEET_DEPLOY_LOCK_TOKEN.
if [[ -n "${FLEET_DEPLOY_LOCK_TOKEN:-}" ]]; then
  if ! lock_read || [[ "$LOCK_SEEN_TOKEN" != "$FLEET_DEPLOY_LOCK_TOKEN" ]]; then
    echo "Deploy-Sperre $lock gehört nicht diesem Lauf (Übergabe von update.sh fehlgeschlagen); nichts geändert." >&2
    exit 2
  fi
elif ! lock_acquire swarm-deploy.sh "${tag_arg:-${FLEET_IMAGE_TAG:-latest}}"; then
  if lock_read; then lock_report >&2; else echo "Deploy-Sperre $lock konnte nicht angelegt werden: $LOCK_ERR" >&2; fi
  exit 1
fi
migration_running=0
work_dir=$(mktemp -d "${TMPDIR:-/tmp}/${STACK}-deploy.XXXXXX")
cleanup() {
  rm -rf "$work_dir"
  if [[ $migration_running == 1 ]]; then
    echo "Migration state uncertain; deployment lock retained: $lock. Inspect task before manually removing lock." >&2
  else
    docker config rm "$lock" >/dev/null
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

secrets=("$FLEET_TOTP_SECRET" "$FLEET_ALERTS_SECRET")
[[ -z "${DB_HOST:-}" ]] || secrets+=("$DB_PASSWORD_SECRET")
[[ -z "${FLEET_TOTP_PREVIOUS_SECRET:-}" ]] || secrets+=("$FLEET_TOTP_PREVIOUS_SECRET")
docker secret inspect "${secrets[@]}" >/dev/null || die "Docker-Secret fehlt: ${secrets[*]}"
docker volume inspect "${STACK}_data" >/dev/null || die "Datenvolume ${STACK}_data fehlt (setup.sh)."

firewall_widen # a changed PUBLISHED_PORT must not be open for everyone

FLEET_IMAGE=$(resolve_image "${image_arg:-${tag_arg:-${FLEET_IMAGE_TAG:-${FLEET_IMAGE_REF:-latest}}}}")
export FLEET_IMAGE

# Lines for something this installation does not have right now are left out.
drop=()
[[ -n "${DB_HOST:-}" ]] || drop+=(-e '/# mariadb$/d')
[[ -n "${FLEET_TOTP_PREVIOUS_SECRET:-}" ]] || drop+=(-e '/# totp-previous$/d')
sed "${drop[@]+"${drop[@]}"}" -e '' "$SCRIPT_DIR/stack.yaml" > "$work_dir/stack.yaml"
cp "$SCRIPT_DIR/entrypoint.sh" "$SCRIPT_DIR/healthcheck.sh" "$work_dir/"
# Everything but the `fleet:` service block (up to the next service or top-level key).
without_fleet() { awk '/^  fleet:$/ { skip = 1; next } skip && /^(  )?[^ #]/ { skip = 0 } !skip' "$1"; }
# While the TOTP key is being changed, only an image that reads the previous key may run: an older one would
# refuse every sign-in with a code that is not re-encrypted yet. Checked before anything is migrated.
if [[ -n "${FLEET_TOTP_PREVIOUS_SECRET:-}" ]]; then
  docker run --rm --network none --entrypoint python "$FLEET_IMAGE" \
    -c 'from fleet.totp_crypto import TOTP_KEY_PREVIOUS_ENV' >/dev/null 2>&1 ||
    die "Dieses Image kann den offenen TOTP-Schlüsselwechsel nicht (oder ließ sich nicht prüfen). Neueres Image nehmen oder zuerst settings.sh --rotate FLEET_TOTP_KEY abschließen. Nichts ausgerollt."
fi
without_fleet "$work_dir/stack.yaml" > "$work_dir/migrate.yaml"

content_hash() { openssl dgst -sha256 "$1" | awk '{print substr($NF,1,16)}'; }
FLEET_ENTRYPOINT_CONFIG="${STACK}_entry_$(content_hash "$SCRIPT_DIR/entrypoint.sh")"
FLEET_HEALTHCHECK_CONFIG="${STACK}_health_$(content_hash "$SCRIPT_DIR/healthcheck.sh")"
export FLEET_ENTRYPOINT_CONFIG FLEET_HEALTHCHECK_CONFIG

compose_args=(--compose-file="$work_dir/stack.yaml")
[[ ! -f "$override_file" ]] || compose_args+=(--compose-file="$override_file")
for f in ${STACK_EXTRA_FILES:-}; do compose_args+=(--compose-file="$f"); done
# Like the template, the overlays apply to the migration job too (a database behind an overlay network), without
# their `fleet:` blocks. A file that says nothing about `migrate` is left out there.
migrate_args=(--compose-file="$work_dir/migrate.yaml")
n=0
for f in "$override_file" ${STACK_EXTRA_FILES:-}; do
  if [[ ! -f "$f" ]] || ! grep -q '^  migrate:' "$f"; then continue; fi
  n=$((n+1))
  without_fleet "$f" > "$work_dir/overlay$n.yaml"
  migrate_args+=(--compose-file="$work_dir/overlay$n.yaml")
done
# Compared after the rollout, so a rollback of settings alone is noticed as well.
FLEET_ROLLOUT_REV=$(
  { cat "$env_file" "$work_dir/stack.yaml"; [[ ! -f "$override_file" ]] || cat "$override_file"
    printf '%s %s %s\n' "$FLEET_IMAGE" "$FLEET_ENTRYPOINT_CONFIG" "$FLEET_HEALTHCHECK_CONFIG"; } |
    openssl dgst -sha256 | awk '{print $NF}'
)
export FLEET_ROLLOUT_REV
[[ -z "${FLEET_ROLLOUT_REV_FILE:-}" ]] || printf '%s' "$FLEET_ROLLOUT_REV" > "$FLEET_ROLLOUT_REV_FILE"

# The DB is external: the one-shot migration below fails (without retry) if the DB is unreachable.
swarm_write docker stack deploy --detach=true --resolve-image never --with-registry-auth \
  "${migrate_args[@]}" "$STACK"
# A Fleet deployed by older scripts has an entrypoint that refuses a database newer than its image: after a migration
# Swarm's automatic rollback would not start. So the running version gets the current entrypoint first.
entry=$(docker service inspect --format '{{range .Spec.TaskTemplate.ContainerSpec.Configs}}{{if eq .File.Name "/fleet-entrypoint.sh"}}{{.ConfigName}}{{end}}{{end}}' "${STACK}_fleet" 2>/dev/null || true)
if [[ -n "$entry" && "$entry" != "$FLEET_ENTRYPOINT_CONFIG" ]] && (service="${STACK}_fleet" healthy_task >/dev/null 2>&1); then
  echo "Die laufende Version bekommt zuerst den neuen Entrypoint (kurzer Neustart), damit der Rückweg offen bleibt."
  swarm_write docker service update --config-rm "$entry" --config-add "source=$FLEET_ENTRYPOINT_CONFIG,target=/fleet-entrypoint.sh" \
    --no-resolve-image --with-registry-auth "${STACK}_fleet" >/dev/null
  switched=$(docker service inspect --format '{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}' "${STACK}_fleet")
  [[ "$switched" == completed ]] || die "Der neue Entrypoint läuft mit der bisherigen Version nicht ($switched); nichts migriert."
fi
old_tasks=$(docker service ps --no-trunc --format '{{.ID}}' "${STACK}_migrate")
swarm_write docker service scale --detach=true "${STACK}_migrate=0" >/dev/null
migration_running=1
swarm_write docker service update --detach --image "$FLEET_IMAGE" --with-registry-auth --no-resolve-image --force --replicas 1 "${STACK}_migrate" >/dev/null
state=''
for ((i=0; i<120; i++)); do
  task=''
  while IFS= read -r candidate; do
    if [[ -n "$candidate" ]] && ! grep -Fxq "$candidate" <<< "$old_tasks"; then task=$candidate; break; fi
  done < <(docker service ps --no-trunc --format '{{.ID}}' "${STACK}_migrate")
  if [[ -z "$task" ]]; then sleep 2; continue; fi
  state=$(docker inspect --format '{{.Status.State}}' "$task")
  case "$state" in
    complete) migration_running=0; break ;;
    failed|rejected)
      migration_running=0
      docker service logs --raw --tail 20 "${STACK}_migrate" >&2 || true
      echo "Migration failed: $task" >&2
      [[ ! -f "$override_file" ]] || echo "Liegt die Datenbank in einem Netz aus override.yaml? Dann dort auch migrate eintragen (override.example.yaml)." >&2
      exit 1 ;;
  esac
  sleep 2
done
[[ "$state" == complete ]] || { echo 'Migration timeout' >&2; exit 1; }
docker service logs --raw --tail 3 "${STACK}_migrate" 2>/dev/null || true
FLEET_REPLICAS=1 swarm_write docker stack deploy --detach=true --resolve-image never --with-registry-auth "${compose_args[@]}" "$STACK"
echo "Migration fertig, Rollout gestartet. Vor der Übernahme die Gesundheit prüfen."
