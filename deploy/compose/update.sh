#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -Eeuo pipefail

# shellcheck source=scripts/db-common.sh
source "$(dirname "$0")/../../scripts/db-common.sh"
resolve_compose_env
if [[ ! -f "$compose_env" ]]; then
  echo 'Missing ./.env in the project folder. Run deploy/compose/setup.sh IMAGE_TAG first.' >&2
  exit 2
fi
trap 'echo "Fleet update failed. Check docker compose ps and docker compose logs fleet." >&2' ERR

# shellcheck source=deploy/swarm/changes.sh
source "$(dirname "$0")/../swarm/changes.sh"
image=$(compose config --images)
# The pull replaces a moving tag in place: read the running revision first (no local image = fresh install).
running_revision=
if docker image inspect "$image" >/dev/null 2>&1; then
  have_running=1
  running_revision=$(image_label "$image" "$revision_label")
else
  have_running=
fi
compose pull fleet
digest=$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image")
if [[ -z "$digest" ]]; then
  echo "No registry digest found for $image." >&2
  exit 1
fi
printf 'Pulled %s\n%s\n' "$image" "$digest"
# Before the old process is stopped: what the pulled image brings compared to the running one.
[[ -z "$have_running" ]] || show_whats_new "$image" "" "$running_revision" || true

# Run the image's migrations before serving traffic, with the old process stopped.
compose stop fleet
prepare_volume
compose run --rm -T --no-deps --pull never fleet python -c \
  'import os; from fleet.storage import upgrade; upgrade(os.environ["FLEET_DATABASE_URL"])'
if ! compose up -d --force-recreate --pull never --wait --wait-timeout 120 fleet; then
  compose ps >&2 || true
  echo 'Fleet failed to start or pass /healthz within 120 seconds. Check docker compose logs fleet.' >&2
  exit 1
fi
echo 'Fleet passed /healthz.'
