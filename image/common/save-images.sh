#!/usr/bin/env bash
# save-images.sh OUTDIR PLATFORM AGENT_DIGEST THERMOCTL_DIGEST
#
# Writes thermoctl-agent.tar and thermoctl.tar for the system image
# (thermoctl-preload loads them on the first boot). Runs on the build host.
#
# A throwaway Docker with the containerd image store does the pull: only that
# store keeps the pulled index digest through save and load, and the watchdog
# tags and the agent reads the image by exactly that repository digest. The
# build host's own Docker may use the classic store, which loses it.
set -euo pipefail

DIND_IMAGE="docker:29-dind@sha256:2e5afaf0dca61bfd7da2939d4d446772b9fdcd2f9da0d18a4613d4a454dfb30c"

if [ $# -ne 4 ]; then
  echo "usage: save-images.sh OUTDIR PLATFORM AGENT_DIGEST THERMOCTL_DIGEST" >&2
  exit 2
fi
out="$1" platform="$2"
for digest in "$3" "$4"; do
  if ! [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "save-images.sh: not sha256:<64 lowercase hex>: $digest" >&2
    exit 2
  fi
done

mkdir -p "$out"
helper="thermoctl-save-images-$$"
trap 'docker rm -fv "$helper" >/dev/null 2>&1 || true' EXIT
docker run -d --privileged --name "$helper" -e DOCKER_TLS_CERTDIR= "$DIND_IMAGE" >/dev/null
for _ in $(seq 60); do
  docker exec "$helper" docker info >/dev/null 2>&1 && break
  sleep 1
done

# name, digest; the repositories are agent.sources.ALLOWED_SOURCES (test enforced).
# Both platforms are pulled and saved: only then does the archive keep the
# index digest (measured: `save --platform` loses it on load).
save() {
  local repo="ghcr.io/magicalwig34653/$1" each
  for each in linux/amd64 linux/arm64; do
    docker exec "$helper" docker pull --quiet --platform "$each" "$repo@$2"
  done
  docker exec "$helper" docker tag "$repo@$2" "$repo:preload"
  docker exec "$helper" docker save "$repo:preload" >"$out/$1.tar"
  # Load it the way the device does and prove digest and platform are there.
  docker exec "$helper" docker image rm -f "$repo:preload" >/dev/null
  docker exec -i "$helper" docker load <"$out/$1.tar"
  if ! docker exec "$helper" docker image inspect "$repo@$2" >/dev/null \
    || ! docker exec "$helper" docker create --platform "$platform" "$repo@$2" true >/dev/null; then
    echo "save-images.sh: $1.tar lost the image digest $2 or $platform" >&2
    exit 1
  fi
}
save thermoctl-agent "$3"
save thermoctl "$4"
