#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
#
# thermoctl-usb-gadget -- turns the USB-C port into the technician's access:
# one cable, two functions (image/common/technician/README.md):
#
#   - CDC-NCM network (tcgadget0, 172.30.7.1/28) for SSH with a certificate; the laptop
#     gets its address by DHCP (thermoctl-usb-dhcp.service);
#     NCM rather than ECM/RNDIS because Linux, macOS and Windows 11 all
#     drive it without an extra driver. The interface name is fixed in
#     configfs (`ifname`): the kernel's default `usb%d` goes to whichever USB
#     network device appears first, and a USB adapter in host mode could take
#     `usb0` before the gadget, so the firewall rule, NetworkManager's
#     exclusion and the address would sit on the wrong device;
#   - CDC-ACM serial (ttyGS0) with a login console (serial-getty@ttyGS0).
#
# Fails when the board has no USB device controller (an x86 mini PC, or a
# board without OTG): ssh.service requires this unit, so sshd then does not
# start at all -- fail closed, the serial console remains.
#
# Idempotent: a gadget that is already bound is left alone; only the address
# is (re)applied.
set -euo pipefail

CONFIGFS="${THERMOCTL_GADGET_CONFIGFS:-/sys/kernel/config}"
UDC_DIR="${THERMOCTL_GADGET_UDC_DIR:-/sys/class/udc}"
GADGET="$CONFIGFS/usb_gadget/thermoctl"
IFACE="tcgadget0"
ADDRESS="172.30.7.1/28"

modprobe libcomposite

udc=""
for entry in "$UDC_DIR"/*; do
  [ -e "$entry" ] || continue
  udc="$(basename -- "$entry")"
  break
done
if [ -z "$udc" ]; then
  echo "thermoctl-usb-gadget: Kein USB-Device-Controller unter $UDC_DIR; USB-C-Zugang bleibt aus." >&2
  exit 1
fi

bound=""
if [ -f "$GADGET/UDC" ]; then
  bound="$(tr -d '[:space:]' <"$GADGET/UDC")"
fi

if [ -z "$bound" ]; then
  mkdir -p "$GADGET"
  # Linux Foundation multifunction composite gadget ids.
  echo 0x1d6b >"$GADGET/idVendor"
  echo 0x0104 >"$GADGET/idProduct"
  echo 0xEF >"$GADGET/bDeviceClass"
  echo 0x02 >"$GADGET/bDeviceSubClass"
  echo 0x01 >"$GADGET/bDeviceProtocol"
  mkdir -p "$GADGET/strings/0x409"
  echo "thermoctl" >"$GADGET/strings/0x409/manufacturer"
  echo "thermoctl Gateway (Technikerzugang)" >"$GADGET/strings/0x409/product"
  mkdir -p "$GADGET/configs/c.1/strings/0x409"
  echo "NCM + Konsole" >"$GADGET/configs/c.1/strings/0x409/configuration"
  echo 250 >"$GADGET/configs/c.1/MaxPower"
  mkdir -p "$GADGET/functions/ncm.$IFACE" "$GADGET/functions/acm.$IFACE"
  # Only writable before the function is bound to a UDC (below). The kernel takes a
  # template with exactly one %d and refuses a plain name (EINVAL); the only interface
  # of this template gets 0, which is $IFACE.
  echo "${IFACE%0}%d" >"$GADGET/functions/ncm.$IFACE/ifname"
  for function in "ncm.$IFACE" "acm.$IFACE"; do
    if [ ! -e "$GADGET/configs/c.1/$function" ]; then
      ln -s "$GADGET/functions/$function" "$GADGET/configs/c.1/$function"
    fi
  done
  echo "$udc" >"$GADGET/UDC"
fi

ip addr replace "$ADDRESS" dev "$IFACE"
ip link set "$IFACE" up
