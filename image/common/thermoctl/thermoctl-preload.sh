#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
#
# thermoctl-preload -- hands the container images shipped in the system image
# to Docker on the first boot (image/common/save-images.sh wrote the
# archives). No registry is asked. An archive is deleted once it is loaded, so
# later boots do nothing; a failed load keeps it for the next try.
#
# `:current` is what compose.yml starts. The `:preload` tag stays: it gives the
# image its repository digest, which the watchdog tags by and the agent reads.
set -euo pipefail

DIR="${THERMOCTL_IMAGE_DIR:-/usr/local/share/thermoctl/images}"

for name in thermoctl-agent thermoctl; do
  archive="$DIR/$name.tar"
  [ -f "$archive" ] || continue
  docker load -i "$archive"
  docker tag "ghcr.io/magicalwig34653/$name:preload" "$name:current"
  rm -f -- "$archive"
done
