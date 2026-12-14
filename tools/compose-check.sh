#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Compose smoke test (card 1394B529): copy exactly the files of the deploy branch,
# run deploy/compose/setup.sh, then deploy/compose/update.sh without editing anything
# and ask /healthz. The image is built here and only exists locally, nothing is
# pushed: a `docker` shim skips the registry pull and answers for the registry digest.
set -euo pipefail

[[ $# == 1 && ( "$1" == amd64 || "$1" == arm64 ) ]] || {
  echo 'Usage: tools/compose-check.sh amd64|arm64 (needs Docker and a free port 8100)' >&2
  exit 2
}
cd "$(dirname "$0")/.."
arch=$1
tag="smoke-$arch-$$"
image="ghcr.io/magicalwig34653/thermoctl-fleet:$tag"
export COMPOSE_PROJECT_NAME="fleet-compose-smoke-$$"
# Only what setup.sh writes may configure the stack.
unset FLEET_ENV_FILE FLEET_IMAGE_TAG
dir=$(mktemp -d)

compose() {
  docker compose --env-file "$dir/.env" -f "$dir/deploy/compose/compose.yaml" "$@"
}
cleanup() {
  status=$?
  if [[ -f "$dir/.env" ]]; then
    [[ $status == 0 ]] || compose logs --no-color >&2 || true
    compose down --volumes --timeout 10 || true
  fi
  docker image rm "$image" >/dev/null 2>&1 || true
  rm -rf -- "$dir"
}
trap cleanup EXIT

docker build --platform "linux/$arch" -f docker/Dockerfile.fleet -t "$image" .
[[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" == "linux/$arch" ]]
python3 - "$dir" <<'PY'
import runpy
import shutil
import sys
from pathlib import Path

checker = runpy.run_path("scripts/check-deploy.py")
for source, target in checker["export_mapping"](Path.cwd()).items():
    destination = Path(sys.argv[1], target)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
PY
"$dir/deploy/compose/setup.sh" "$tag"
mkdir "$dir/shim"
cat > "$dir/shim/docker" <<SHIM
#!/usr/bin/env bash
case " \$* " in
  *' pull fleet ') exit 0 ;;
  *'.RepoDigests'*) echo 'local-build-no-registry-digest'; exit 0 ;;
esac
exec '$(command -v docker)' "\$@"
SHIM
chmod +x "$dir/shim/docker"
PATH="$dir/shim:$PATH" "$dir/deploy/compose/update.sh"
curl --fail --silent --show-error --max-time 10 http://127.0.0.1:8100/healthz
echo
echo "Compose smoke passed (linux/$arch)."
