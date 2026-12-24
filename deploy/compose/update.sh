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
# What runs is the image of the existing container (running or stopped), not the one of the tag in .env: that tag may
# be new and not local yet. Read it before the pull. No container = fresh install.
containers=$(compose ps -aq fleet)
running_image=
running_revision=
if [[ -n "$containers" ]]; then
  # `ps -a` also lists leftover `compose run` containers: they are not the service.
  # shellcheck disable=SC2086 # one ID per word
  running_image=$(docker inspect --format \
    '{{if ne (index .Config.Labels "com.docker.compose.oneoff") "True"}}{{.Image}}{{end}}' $containers |
    awk 'NF && !seen++')
fi
[[ -z "$running_image" ]] || running_revision=$(image_label "$running_image" "$revision_label")
compose pull fleet
digest=$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image")
if [[ -z "$digest" ]]; then
  echo "No registry digest found for $image." >&2
  exit 1
fi
printf 'Pulled %s\n%s\n' "$image" "$digest"
# Before the old process is stopped: what the pulled image brings compared to the running one.
[[ -z "$running_image" ]] || show_whats_new "$image" "$running_image" "$running_revision" || true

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
