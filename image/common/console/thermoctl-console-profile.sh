# shellcheck shell=sh
# SPDX-License-Identifier: AGPL-3.0-only
# /etc/profile.d/thermoctl-console.sh -- read by the login shell of every user
# (POSIX sh syntax). Only the technician's interactive login is handed to the
# console menu; the menu ends the session when the technician logs out of it.
#
# Fail open on purpose: if the menu, sudo or its sudoers rule is missing or
# broken, the technician keeps a plain shell and can repair it. A console that
# locks out its only user is worse than one without a menu.
if [ -z "${THERMOCTL_CONSOLE_ACTIVE:-}" ] && [ "$(id -un 2>/dev/null)" = techniker ]; then
  case $- in
    *i*)
      _tc_bin=${THERMOCTL_CONSOLE_BIN:-/usr/local/bin/thermoctl-console}
      if [ -x "$_tc_bin" ]; then
        if sudo -n "$_tc_bin"; then
          exit 0
        fi
        echo "thermoctl: console menu unavailable, plain shell" >&2
      fi
      unset _tc_bin
      ;;
  esac
fi
