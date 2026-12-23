#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# thermoctl gateway console: a numbered menu for the technician on the serial
# console (USB-C gadget, UART) or over SSH, in the spirit of OPNsense's
# console. Board card 14C1F65B; image/common/console/README.md.
#
# Emergency use is the design point: this script needs bash, coreutils and
# whatever system tool a single entry calls (nmcli, systemctl, docker,
# journalctl, ip, df). It needs no network, no Python, no thermoctl and no
# running agent -- every entry that cannot reach its tool says so and the
# menu stays up. Language rule (CLAUDE.md, section 18.4): Go or shell on the
# bare system, Python only inside the container.
#
# It runs as root (the technician reaches it through one sudoers rule, see
# thermoctl-console.sudoers) and starts the emergency shell as the
# technician again, never as root.
#
# THERMOCTL_CONSOLE_ROOT prefixes the file paths it reads and changes; it is
# for tests only (sudo drops the variable on a device, env_reset).
set -u
export LC_ALL=C

# Running as root: trust nothing from the caller's environment. sudo's
# env_reset already drops these, but the menu does not rely on that alone --
# a later `env_keep` or SETENV must not turn a test variable into a root
# `rm`/`find` under a chosen prefix, nor a technician-owned PATH into root
# code execution. /usr/bin/id by path: PATH is not trusted yet.
if [ "$(/usr/bin/id -u)" = 0 ]; then
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
  export PATH
  unset THERMOCTL_CONSOLE_ROOT
fi
ROOT="${THERMOCTL_CONSOLE_ROOT:-}"
AGENT_DATA="$ROOT/var/lib/thermoctl-agent"
WATCHDOG_STATE="$ROOT/var/lib/thermoctl-watchdog/state.env"
AGENT_CONTAINER=thermoctl-agent
THERMOCTL_CONTAINER=thermoctl
WIFI_PROFILE=thermoctl-console-wifi
FIRSTBOOT_WIFI_PROFILE=thermoctl-firstboot-wifi
NA="not available"

# Ctrl-C must not end the console (a technician on a serial line hits it by
# reflex). bash's read does not return on a trapped signal, so it is ignored
# outright; the emergency shell resets it for itself.
trap '' INT

say() { printf '%s\n' "$*"; }
# Log text is not ours: drop control characters (terminal escape sequences)
# before it reaches the technician's terminal. Keeps newline and tab.
plain() { tr -d '\000-\010\013-\037\177'; }
ask() { # ask <prompt> -> $REPLY ; returns 1 at end of input
  printf '%s' "$1"
  IFS= read -r REPLY
}
confirm_word() { # confirm_word <word> -> 0 if the technician typed it
  ask "Type $1 to continue: " || exit 0
  [ "$REPLY" = "$1" ]
}
confirm_yes() {
  ask "$1 (yes/no): " || exit 0
  [ "$REPLY" = yes ]
}

# ---------------------------------------------------------------------------
# 1) Status
# ---------------------------------------------------------------------------

os_version() {
  local name
  name=$(sed -n 's/^PRETTY_NAME="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$ROOT/etc/os-release" 2>/dev/null | head -n 1)
  say "${name:-$NA}"
}

state_value() { sed -n "s/^$1=//p" "$WATCHDOG_STATE" 2>/dev/null | head -n 1; }

status_screen() {
  local value temp
  say "--- Status ---"
  say "System:          $(os_version)"
  value=$(state_value desired)
  say "Agent image:     ${value:-$NA} (desired)"
  value=$(state_value proven)
  say "                 ${value:-$NA} (proven)"
  if [ -f "$AGENT_DATA/device_private_key.pem" ]; then
    value=$(head -n 1 "$AGENT_DATA/registration_status" 2>/dev/null)
    say "Fleet pairing:   paired (${value:-status unknown})"
  else
    say "Fleet pairing:   not paired"
  fi
  value=$(docker ps --filter "name=^${AGENT_CONTAINER}\$" --format '{{.Status}}' 2>/dev/null)
  say "Agent container: ${value:-$NA}"
  value=$(systemctl is-active thermoctl-watchdog 2>/dev/null)
  say "Watchdog:        ${value:-$NA}"
  value=$(systemctl is-active chrony 2>/dev/null)
  say "Time sync:       ${value:-$NA}"
  # Only boards with a USB device port have the gadget (an x86 box has none).
  if [ -n "$(ls "$ROOT/sys/class/udc" 2>/dev/null)" ]; then
    value=$(systemctl is-active thermoctl-usb-dhcp 2>/dev/null)
    say "USB-C access:    ssh techniker@172.30.7.1 (DHCP: ${value:-$NA})"
  fi
  say "Addresses:"
  value=$(ip -brief address 2>/dev/null) || value=""
  if [ -n "$value" ]; then printf '%s\n' "$value" | sed 's/^/  /'; else say "  $NA"; fi
  say "Connections (Ethernet / Wi-Fi / LTE):"
  value=$(nmcli -t -f DEVICE,TYPE,STATE device status 2>/dev/null) || value=""
  if [ -n "$value" ]; then printf '%s\n' "$value" | sed 's/^/  /'; else say "  $NA"; fi
  say "Disk:"
  value=$(df -h / 2>/dev/null) || value=""
  if [ -n "$value" ]; then printf '%s\n' "$value" | sed 's/^/  /'; else say "  $NA"; fi
  temp=$(head -n 1 "$ROOT/sys/class/thermal/thermal_zone0/temp" 2>/dev/null)
  case "$temp" in
    '' | *[!0-9]*) say "Temperature:     $NA" ;;
    *) say "Temperature:     $((temp / 1000)).$(((temp % 1000) / 100)) C" ;;
  esac
}

# ---------------------------------------------------------------------------
# 2) Network
# ---------------------------------------------------------------------------

valid_ipv4() { # valid_ipv4 <a.b.c.d> [with-prefix]
  local addr=$1 prefix="" octet
  if [ "${2:-}" = prefix ]; then
    case "$addr" in */*) prefix=${addr#*/}; addr=${addr%/*} ;; *) return 1 ;; esac
    [[ "$prefix" =~ ^[0-9]{1,2}$ ]] && [ "$prefix" -le 32 ] || return 1
  fi
  [[ "$addr" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
  local IFS=.
  for octet in $addr; do [ "$((10#$octet))" -le 255 ] || return 1; done
}

ethernet_profile() { # name of the first Ethernet connection profile
  local line
  while IFS= read -r line; do
    if [ "${line##*:}" = 802-3-ethernet ]; then say "${line%:*}"; return 0; fi
  done < <(nmcli -t -f NAME,TYPE connection show 2>/dev/null)
  return 1
}

set_wifi() {
  local ssid pass
  ask "SSID: " || exit 0
  ssid=$REPLY
  if [ "${#ssid}" -lt 1 ] || [ "${#ssid}" -gt 32 ] || [[ "$ssid" == *[[:cntrl:]]* ]]; then
    say "SSID must be 1 to 32 characters, no control characters."
    return
  fi
  printf 'Passphrase: '
  IFS= read -rs pass || exit 0
  printf '\n'
  if ! { { [ "${#pass}" -ge 8 ] && [ "${#pass}" -le 63 ] && [[ "$pass" != *[![:print:]]* ]]; } \
    || { [ "${#pass}" -eq 64 ] && [[ "$pass" != *[!0-9a-fA-F]* ]]; }; }; then
    say "Passphrase must be 8 to 63 printable characters (or 64 hex digits)."
    return
  fi
  local saved=1
  if nmcli connection show "$WIFI_PROFILE" >/dev/null 2>&1; then
    nmcli connection modify "$WIFI_PROFILE" 802-11-wireless.ssid "$ssid" \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$pass" connection.autoconnect yes \
      >/dev/null 2>&1 && saved=0
  else
    nmcli connection add type wifi ifname '*' con-name "$WIFI_PROFILE" ssid "$ssid" \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$pass" connection.autoconnect yes \
      >/dev/null 2>&1 && saved=0
  fi
  if [ "$saved" -eq 0 ]; then
    say "Wi-Fi saved. It connects when the network is in range."
  else
    say "Wi-Fi could not be saved (NetworkManager refused it)."
  fi
}

set_static() {
  local profile addr gw dns
  profile=$(ethernet_profile) || { say "No Ethernet connection profile found."; return; }
  ask "Address/prefix (e.g. 192.168.1.50/24): " || exit 0
  addr=$REPLY
  valid_ipv4 "$addr" prefix || { say "'$addr' is not a valid IPv4 address with prefix."; return; }
  ask "Gateway: " || exit 0
  gw=$REPLY
  valid_ipv4 "$gw" || { say "'$gw' is not a valid IPv4 address."; return; }
  ask "DNS server (empty for none): " || exit 0
  dns=$REPLY
  if [ -n "$dns" ] && ! valid_ipv4 "$dns"; then say "'$dns' is not a valid IPv4 address."; return; fi
  if nmcli connection modify "$profile" ipv4.method manual ipv4.addresses "$addr" \
    ipv4.gateway "$gw" ipv4.dns "$dns" >/dev/null 2>&1 \
    && nmcli connection up "$profile" >/dev/null 2>&1; then
    say "Static address applied."
  else
    say "Static address could not be applied (NetworkManager refused it)."
  fi
}

set_dhcp() {
  local profile
  profile=$(ethernet_profile) || { say "No Ethernet connection profile found."; return; }
  if nmcli connection modify "$profile" ipv4.method auto ipv4.addresses "" ipv4.gateway "" ipv4.dns "" >/dev/null 2>&1 \
    && nmcli connection up "$profile" >/dev/null 2>&1; then
    say "DHCP applied."
  else
    say "DHCP could not be applied (NetworkManager refused it)."
  fi
}

network_menu() {
  while true; do
    say ""
    say "--- Network ---"
    say " 1) Show connections"
    say " 2) Set Wi-Fi (SSID and passphrase)"
    say " 3) LAN: static address"
    say " 4) LAN: back to DHCP"
    say " 0) Back"
    ask "Choice: " || exit 0
    case "$REPLY" in
      1) nmcli -t -f NAME,TYPE,DEVICE connection show 2>/dev/null || say "$NA" ;;
      2) set_wifi ;;
      3) set_static ;;
      4) set_dhcp ;;
      0) return ;;
      "") ;;
      *) say "Unknown choice." ;;
    esac
  done
}

# ---------------------------------------------------------------------------
# 3) Reset fleet pairing, 6) Factory reset
# ---------------------------------------------------------------------------

stop_agent() {
  local found
  if docker stop "$AGENT_CONTAINER" >/dev/null 2>&1; then return 0; fi
  # A container that does not exist is not running either: that is exactly
  # when a reset is wanted. Docker itself being down is not "absent".
  if found=$(docker ps -a --filter "name=^${AGENT_CONTAINER}\$" --format '{{.ID}}' 2>/dev/null) \
    && [ -z "$found" ]; then
    return 0
  fi
  say "Failed: could not stop the agent container; nothing was changed."
  return 1
}

remove_pairing_files() {
  rm -f -- "$AGENT_DATA/device_private_key.pem" "$AGENT_DATA/agent_token" \
    "$AGENT_DATA/registration_status" "$AGENT_DATA/registration_pending" 2>/dev/null
}

reset_pairing() {
  say "This removes the device key and token. The gateway is no longer paired"
  say "with the fleet server until it registers again, which needs a new"
  say "registration file from Fleet on the boot partition."
  if ! confirm_word RESET; then say "Cancelled."; return; fi
  stop_agent || return
  if ! remove_pairing_files; then
    say "Failed: could not remove the pairing files; the pairing may be incomplete."
    return
  fi
  say "Fleet pairing removed. Start the agent again under 'Restart services'."
}

factory_reset() {
  say "FACTORY RESET: removes the agent's data (pairing, backups, state) and"
  say "the stored Wi-Fi profiles, then reboots. The shipped image stays."
  if ! confirm_word FACTORY-RESET; then say "Cancelled."; return; fi
  stop_agent || return
  # Judge by what is left, not by find's exit status (BSD find returns 0
  # after a failed unlink).
  find "$AGENT_DATA" -mindepth 1 -delete 2>/dev/null
  if [ -n "$(ls -A "$AGENT_DATA" 2>/dev/null)" ]; then
    say "Failed: could not empty the agent's data directory; not rebooting."
    return
  fi
  nmcli connection delete "$WIFI_PROFILE" >/dev/null 2>&1
  nmcli connection delete "$FIRSTBOOT_WIFI_PROFILE" >/dev/null 2>&1
  say "Rebooting..."
  systemctl reboot
  exit 0
}

# ---------------------------------------------------------------------------
# 4) Restart services, 5) View logs
# ---------------------------------------------------------------------------

restart_service() { # restart_service <label> <command...>
  local label=$1
  shift
  if "$@" >/dev/null 2>&1; then say "$label restarted."; else say "$label: restart failed."; fi
}

services_menu() {
  while true; do
    say ""
    say "--- Restart services ---"
    say " 1) Agent container"
    say " 2) Watchdog"
    say " 3) NetworkManager"
    say " 4) Time sync (chrony)"
    say " 5) Heating controller (thermoctl)"
    say " 0) Back"
    ask "Choice: " || exit 0
    case "$REPLY" in
      1) restart_service Agent docker restart "$AGENT_CONTAINER" ;;
      2) restart_service Watchdog systemctl restart thermoctl-watchdog ;;
      3) restart_service NetworkManager systemctl restart NetworkManager ;;
      4) restart_service "Time sync" systemctl restart chrony ;;
      5) restart_service "Heating controller" docker restart "$THERMOCTL_CONTAINER" ;;
      0) return ;;
      "") ;;
      *) say "Unknown choice." ;;
    esac
  done
}

# thermoctl writes the one-time code for its first setup to its own log only
# (thermoctl/app.py), valid for an hour; a restart issues the next one.
setup_code() {
  local line
  line=$(docker logs "$THERMOCTL_CONTAINER" 2>&1 | grep 'Einmal-Token' | tail -n 1 | plain)
  if [ -n "$line" ]; then
    say "$line"
    say "Expired or refused: restart the heating controller (Restart services, 5)."
  else
    say "No setup code. If the setup is still open: Restart services, 5."
  fi
}

logs_menu() {
  while true; do
    say ""
    say "--- View logs (last 200 lines) ---"
    say " 1) Agent"
    say " 2) Watchdog"
    say " 3) System"
    say " 4) Fleet registration (verification code)"
    say " 5) Heating controller (setup code)"
    say " 0) Back"
    ask "Choice: " || exit 0
    case "$REPLY" in
      1) docker logs --tail 200 "$AGENT_CONTAINER" 2>&1 | plain ;;
      2) journalctl --no-pager -n 200 -u thermoctl-watchdog 2>&1 | plain ;;
      3) journalctl --no-pager -n 200 2>&1 | plain ;;
      4) journalctl --no-pager -n 200 -u thermoctl-register 2>&1 | plain ;;
      5) setup_code ;;
      0) return ;;
      "") ;;
      *) say "Unknown choice." ;;
    esac
  done
}

# ---------------------------------------------------------------------------
# 7) Reboot, 8) Power off, 0) Shell
# ---------------------------------------------------------------------------

power() { # power <verb> <systemctl action>
  if confirm_yes "$1 the gateway now?"; then
    say "$1..."
    systemctl "$2"
    exit 0
  fi
  say "Cancelled."
}

emergency_shell() {
  local target=${SUDO_USER:-techniker} home
  say "WARNING: this is a plain shell as '$target', not root. Changes made here are not"
  say "checked by the console and can break the gateway. Type 'exit' to return."
  confirm_yes "Open the shell?" || { say "Cancelled."; return; }
  if [ "$(id -u)" = 0 ]; then
    # Never a root shell: drop to the technician with that user's own HOME.
    home=$(getent passwd "$target" 2>/dev/null | cut -d: -f6)
    (
      trap - INT
      runuser -u "$target" -- env HOME="${home:-/home/$target}" USER="$target" \
        LOGNAME="$target" SHELL=/bin/bash THERMOCTL_CONSOLE_ACTIVE=1 bash -l
    )
  else
    (trap - INT; THERMOCTL_CONSOLE_ACTIVE=1 bash -l)
  fi
}

main_menu() {
  while true; do
    say ""
    say "=== thermoctl gateway console ==="
    say " 1) Status"
    say " 2) Network"
    say " 3) Reset fleet pairing"
    say " 4) Restart services"
    say " 5) View logs"
    say " 6) Factory reset"
    say " 7) Reboot"
    say " 8) Power off"
    say " 0) Shell (emergency exit)"
    say " q) Log out"
    ask "Choice: " || exit 0
    case "$REPLY" in
      1) status_screen ;;
      2) network_menu ;;
      3) reset_pairing ;;
      4) services_menu ;;
      5) logs_menu ;;
      6) factory_reset ;;
      7) power Reboot reboot ;;
      8) power "Power off" poweroff ;;
      0) emergency_shell ;;
      q | Q) exit 0 ;;
      "") ;;
      *) say "Unknown choice." ;;
    esac
  done
}

main_menu
