#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
#
# thermoctl-firstboot-emergency-key -- turns the per-device emergency key into
# the password of the `techniker` account, once, on first boot (project
# owner, 2026-12-01, board question EA358503: one key per device, sealed in
# the enclosure, USB-C/console only).
#
# The flash tool (tools/flash/core.py, write_emergency_key) puts only a
# salted SHA-512-crypt hash on the boot partition; the plain key is on the
# sealed sheet. This script checks that the file holds exactly one hash in
# the flash tool's own format (100000 rounds, tools/flash/core.py), sets
# it with `usermod -p` and erases the file. Where the password
# is accepted is decided elsewhere: pam_access lets `techniker` log in on
# the serial consoles only (console-access.conf), and sshd takes
# certificates only (sshd-technician.conf).
#
# A file that is not exactly one hash is erased without touching the
# account. If usermod fails, the file stays for the next boot.
# THERMOCTL_EMERGENCY_KEY_FILE is for tests; the unit does not set it.
set -euo pipefail
export LC_ALL=C

key_file="${THERMOCTL_EMERGENCY_KEY_FILE:-/boot/firmware/thermoctl/emergency-key.sha512}"
account=techniker
# shellcheck disable=SC2016 # a literal regex, nothing to expand
hash_pattern='^\$6\$rounds=100000\$[./0-9A-Za-z]{16}\$[./0-9A-Za-z]{86}$'

erase_file() {
  # FAT has no useful permissions; overwrite before unlinking, as
  # firstboot-wifi.sh does.
  local size
  size=$(wc -c <"$key_file")
  if [ "$size" -gt 0 ]; then
    head -c "$size" /dev/zero | dd of="$key_file" bs=4096 conv=notrunc 2>/dev/null || true
  fi
  rm -f -- "$key_file"
}

reject() {
  echo "thermoctl-firstboot-emergency-key: $1; file removed, account unchanged." >&2
  erase_file
  exit 1
}

if [ ! -e "$key_file" ] && [ ! -L "$key_file" ]; then
  exit 0
fi
if [ ! -f "$key_file" ] || [ -L "$key_file" ]; then
  echo "thermoctl-firstboot-emergency-key: key path is not a regular file" >&2
  rm -f -- "$key_file"
  exit 1
fi
if [ "$(wc -c <"$key_file")" -gt 200 ]; then
  reject "file too large"
fi

lines=()
while IFS= read -r line || [ -n "$line" ]; do
  lines+=("$line")
done <"$key_file"
if [ "${#lines[@]}" -ne 1 ] || ! [[ "${lines[0]}" =~ $hash_pattern ]]; then
  reject "not exactly one SHA-512-crypt hash"
fi

if ! usermod -p "${lines[0]}" "$account"; then
  echo "thermoctl-firstboot-emergency-key: usermod failed; file kept for the next boot." >&2
  exit 1
fi
erase_file
echo "thermoctl-firstboot-emergency-key: emergency key set for $account."
