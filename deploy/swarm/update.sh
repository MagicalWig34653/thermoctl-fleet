#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"

[[ $# -le 1 ]] || fail 'Aufruf: update.sh [IMAGE_REF]'
load_settings
check_override
docker volume inspect "$volume" >/dev/null
docker secret inspect "$FLEET_TOTP_SECRET" "$FLEET_ALERTS_SECRET" >/dev/null
compose_files=("$swarm_dir/stack.yaml")
if external_database; then
  docker secret inspect "$FLEET_DATABASE_SECRET" >/dev/null
  compose_files+=("$swarm_dir/stack.mariadb.yaml")
fi
[[ ! -f "$override_file" ]] || compose_files+=("$override_file")
FLEET_IMAGE=$(resolve_image "${1:-$FLEET_IMAGE_REF}")
export FLEET_IMAGE

# Before anything changes: what the new image brings compared to the running one (a fresh install has none).
# shellcheck source-path=SCRIPTDIR/../.. source=scripts/changes.sh
source "$project_dir/scripts/changes.sh"
running_image=$(service_image 2>/dev/null || true)
[[ -z "$running_image" ]] || show_whats_new "$FLEET_IMAGE" "$running_image" || true

revision=$(openssl dgst -sha256 "$swarm_dir/entrypoint.sh" | awk '{print substr($NF,1,16)}')
export FLEET_ENTRYPOINT_CONFIG="${FLEET_STACK}_entry_$revision"
if ! docker config inspect "$FLEET_ENTRYPOINT_CONFIG" >/dev/null 2>&1; then
  docker config create "$FLEET_ENTRYPOINT_CONFIG" "$swarm_dir/entrypoint.sh" >/dev/null
fi

# Compare a revision of the whole rollout so a config-only rollback is also
# reported as failure when its image remained the same.
FLEET_ROLLOUT_REV=$(
  { cat "$env_file"; cat "${compose_files[@]}"; printf '\n%s\n%s\n' "$FLEET_IMAGE" "$FLEET_ENTRYPOINT_CONFIG"; } |
    openssl dgst -sha256 | awk '{print $NF}'
)
export FLEET_ROLLOUT_REV
docker stack deploy --detach=true "${compose_files[@]/#/--compose-file=}" \
  --resolve-image never --with-registry-auth "$FLEET_STACK"
for (( attempt=0; attempt<90; attempt++ )); do
  status=$(docker service inspect --format \
    '{{if .UpdateStatus}}{{.UpdateStatus.State}}{{else}}initial{{end}} {{.Spec.TaskTemplate.ContainerSpec.Image}} {{index .Spec.TaskTemplate.ContainerSpec.Labels "org.thermoctl-fleet.rollout"}}' "$service")
  read -r state image deployed_revision <<< "$status"
  case "$state" in
    paused|rollback_paused) fail "$service: $state. Task-Logs prüfen." ;;
    initial|completed|rollback_completed)
      if healthy_task; then
        [[ "$image" == "$FLEET_IMAGE" && "$deployed_revision" == "$FLEET_ROLLOUT_REV" ]] ||
          fail "$service: Rückfall abgeschlossen, gesund mit $image."
        # The spec is new, but the healthy container may still be the old
        # one: success only once the NEW task runs and is healthy.
        if [[ "$(running_revision)" == "$FLEET_ROLLOUT_REV" ]]; then
          echo "$service: gesund mit $image."
          exit 0
        fi
      fi ;;
  esac
  sleep 2
done
fail "$service: kein gesundes Ergebnis innerhalb von 180 Sekunden. Task-Logs prüfen."
