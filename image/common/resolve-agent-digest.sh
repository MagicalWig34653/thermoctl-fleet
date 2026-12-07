#!/usr/bin/env bash
# Prints the agent image digest an image.yml build presets in the watchdog
# state. THERMOCTL_AGENT_DIGEST (dispatch input or repository variable) wins;
# without it, the digest of the agent image docker.yml built from this very
# commit (sha-<short>, pushed from main only). Never `latest`: no digest, no
# build. Needs GITHUB_SHA and a docker login that can read the package.
set -euo pipefail

# Same repository as agent.sources.ALLOWED_SOURCES["agent"] (test enforced).
AGENT_REPOSITORY="ghcr.io/magicalwig34653/thermoctl-agent"

digest="${THERMOCTL_AGENT_DIGEST:-}"
if [ -z "$digest" ]; then
  ref="$AGENT_REPOSITORY:sha-${GITHUB_SHA:0:7}"
  if ! digest="$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')"; then
    digest=""
  fi
  if [ -z "$digest" ]; then
    echo "resolve-agent-digest.sh: no agent image $ref; wait for the Docker workflow on main, or pass agent_digest" >&2
    exit 2
  fi
  echo "resolve-agent-digest.sh: using $ref" >&2
fi
if ! [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "resolve-agent-digest.sh: not sha256:<64 lowercase hex> for commit ${GITHUB_SHA:0:7} (sha-${GITHUB_SHA:0:7}): $digest" >&2
  exit 2
fi
printf '%s\n' "$digest"
