#!/usr/bin/env bash
# Prints the thermoctl image digest an image.yml build ships as
# `thermoctl:current`. THERMOCTL_DIGEST (repository variable) wins; without it,
# what thermoctl's release workflow last tagged `latest` (release tags only),
# pinned to its digest here. No digest, no build.
set -euo pipefail

# Same repository as agent.sources.ALLOWED_SOURCES["thermoctl"] (test enforced).
THERMOCTL_REPOSITORY="ghcr.io/magicalwig34653/thermoctl"

digest="${THERMOCTL_DIGEST:-}"
if [ -z "$digest" ]; then
  ref="$THERMOCTL_REPOSITORY:latest"
  digest="$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')" || digest=""
  echo "resolve-thermoctl-digest.sh: using $ref" >&2
fi
if ! [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "resolve-thermoctl-digest.sh: not sha256:<64 lowercase hex>: $digest" >&2
  exit 2
fi
printf '%s\n' "$digest"
