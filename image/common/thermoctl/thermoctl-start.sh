#!/usr/bin/env bash
# thermoctl-start -- starts thermoctl on the gateway (card 8ACFE50A).
# Installed as /usr/local/bin/thermoctl-start, run by thermoctl.service at
# every boot.
#
# 1. Creates thermoctl's secret key once per device (THERMOCTL_SECRET_KEY,
#    session and CSRF signing). Generated here on the device, never shipped in
#    the image and never sent anywhere: every gateway gets its own. The file is
#    root:docker 0640 and lies in /etc/thermoctl-agent, which the restricted
#    shell cannot read (image/common/shell/thermoctl-shell@.service). Group
#    docker, because the watchdog (thermoctl-watchdog, group docker) runs
#    `compose up agent` from the same file and compose reads every service's
#    env file; whoever is in group docker can read thermoctl's environment
#    with `docker inspect` anyway.
# 2. `docker compose up --no-recreate thermoctl`: creates the container the
#    first time, afterwards only starts it. --no-recreate matters: the agent
#    swaps thermoctl to a new digest over the Engine API (section 13); a plain
#    `up` at the next boot would put the image's preloaded version back.
#    --pull never: the image is preloaded, a registry is never asked.
# 3. Before that: a `thermoctl-previous` container means a swap by the agent
#    was never confirmed (power cut, reboot during the health wait). The
#    previous one is put back, so compose sees exactly one thermoctl and the
#    heating runs even if the agent does not come up (card 903DF6BF).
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
# Every boot, not only when created: also repairs a file from an older start.
chown root:docker "$ENV_FILE"
chmod 0640 "$ENV_FILE"

# Nothing is removed before the previous one carries the name: the agent may be
# doing the same at this very moment.
if docker container inspect thermoctl-previous >/dev/null 2>&1; then
  if docker container inspect thermoctl >/dev/null 2>&1; then
    docker rm -f thermoctl-failed >/dev/null 2>&1 || true
    docker rename thermoctl thermoctl-failed || true
  fi
  if docker rename thermoctl-previous thermoctl; then
    docker rm -f thermoctl-failed >/dev/null 2>&1 || true
  else
    docker rename thermoctl-failed thermoctl || true
  fi
fi

exec docker compose -f "$ETC/compose.yml" up -d --pull never --no-recreate thermoctl
