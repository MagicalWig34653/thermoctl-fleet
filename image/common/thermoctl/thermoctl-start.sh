#!/usr/bin/env bash
# thermoctl-start -- starts thermoctl on the gateway (card 8ACFE50A).
# Installed as /usr/local/bin/thermoctl-start, run by thermoctl.service at
# every boot.
#
# 1. Creates thermoctl's secret key once per device (THERMOCTL_SECRET_KEY,
#    session and CSRF signing). Generated here on the device, never shipped in
#    the image and never sent anywhere: every gateway gets its own. The file is
#    0600 root and lies in /etc/thermoctl-agent, which the restricted shell
#    cannot read (image/common/shell/thermoctl-shell@.service).
# 2. `docker compose up --no-recreate thermoctl`: creates the container the
#    first time, afterwards only starts it. --no-recreate matters: the agent
#    swaps thermoctl to a new digest over the Engine API (section 13); a plain
#    `up` at the next boot would put the image's preloaded version back.
#    --pull never: the image is preloaded, a registry is never asked.
set -euo pipefail
umask 077

ETC=/etc/thermoctl-agent
ENV_FILE="$ETC/thermoctl.env"

if [ ! -s "$ENV_FILE" ]; then
  secret="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
  if [ "${#secret}" -ne 64 ]; then
    echo "thermoctl-start: could not read 32 random bytes" >&2
    exit 1
  fi
  tmp="$(mktemp "$ETC/.thermoctl.env.XXXXXX")"
  printf 'THERMOCTL_SECRET_KEY=%s\n' "$secret" >"$tmp"
  chmod 0600 "$tmp"
  mv -f "$tmp" "$ENV_FILE"
fi

exec docker compose -f "$ETC/compose.yml" up -d --pull never --no-recreate thermoctl
