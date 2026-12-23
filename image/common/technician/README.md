# Technician access: USB-C gadget and console only

Decision of the project owner (2026-12-01, board question 763F0B77): a
technician reaches a base station only locally, through the USB-C port or a
serial console. The Ethernet port accepts nothing inbound, neither IPv4 nor
IPv6 link-local, with one exception since the owner's choice of 2026-12-05: the point-to-point link
to the Sonoff Dongle Max (TCP 8883 and 8443 at `172.16.0.1`, only from `172.16.0.2` and `172.20.0.0/28`; card 5EEFBAB1,
`docs/konzept-wohnungs-gateway.md` section 14). Access works without internet, LTE or tenant Wi-Fi.
`image/common/install.sh` step 4b installs everything here;
`tests/test_image_technician_access.py` checks it.

| File | On the device | Purpose |
|---|---|---|
| `nftables.conf` + `thermoctl-firewall.service` | `/etc/thermoctl/nftables.conf` | Inbound default drop on every interface; SSH, ping and DHCP only on `tcgadget0`; on Wi-Fi (`wl*`) only mDNS (UDP 5353), Matter (UDP 5540) and the router's IGMP/MLD queries from private/link-local IPv4 and link-local/ULA IPv6 sources (card 79C4B820, security review in `docs/konzept-wohnungs-gateway.md` section 13, packets proven by `tests/test_firewall_e2e.py`); on Ethernet (`eth0` only) that dongle-link rule; no new forwarded connections from Ethernet, Wi-Fi or LTE (`eth*`, `en*`, `wl*`, `ww*`, `ppp*`). The unit loads only its own table and never unloads it; Debian's `nftables.service`, whose stop/restart empties the whole ruleset including Docker's tables, is masked. |
| `thermoctl-usb-gadget.sh` + `.service` | `/usr/local/bin/thermoctl-usb-gadget` | USB-C as a composite gadget: CDC-NCM network (`tcgadget0`, `172.30.7.1/28`) and CDC-ACM console (`ttyGS0`). The interface name is set in configfs (`ifname`, as the template `tcgadget%d`: the kernel rejects a plain name with EINVAL): the kernel's default `usb0` goes to whichever USB network device appears first, so a USB adapter in host mode could otherwise take it from the gadget. Fails without a USB device controller, which keeps sshd off. |
| `dnsmasq-usb.conf` + `thermoctl-usb-dhcp.service` | `/etc/thermoctl/dnsmasq-usb.conf` | DHCP for the laptop (`172.30.7.2`-`.14`) on `tcgadget0` only, without default gateway and DNS server; `dnsmasq-base` with DNS off. Proven with real packets and a real SSH login by `tests/test_technician_net_e2e.py`. |
| `serial-getty-ttys0-optional.conf` | `/etc/systemd/system/serial-getty@ttyS0.service.d/` | x86 only. Drops the stock unit's hard binding to `dev-ttyS0.device` and starts the login only if the kernel found a UART behind `ttyS0` (`/sys/class/tty/ttyS0/type` is not `0`); otherwise the unit is skipped, not failed, so the system does not end up `degraded`. |
| `systemd-ssh-generator` (masked, no file) | `/etc/systemd/system-generators/systemd-ssh-generator` -> `/dev/null` | Debian 13's generator would hand sshd to AF_UNIX/AF_VSOCK sockets, past `ListenAddress` and the firewall. |
| `sshd-technician.conf` | `/etc/ssh/sshd_config.d/10-thermoctl-technician.conf` | sshd binds `172.30.7.1` only; certificates only, user `techniker`, no passwords, no root. |
| `ssh-after-gadget.conf` | `/etc/systemd/system/ssh.service.d/` | sshd requires the gadget unit and starts after it; `ssh.socket` is masked so nothing listens on port 22 without the gadget. |
| `networkmanager-usb-gadget.conf` | `/etc/NetworkManager/conf.d/` | NetworkManager leaves `tcgadget0` alone. |
| `sysusers-technician.conf` | `/etc/sysusers.d/` | Account `techniker`, password locked until the emergency key is set. |
| `thermoctl-firstboot-emergency-key.sh` + `.service` | `/usr/local/bin/thermoctl-firstboot-emergency-key` | First boot: the hash of the per-device emergency key from the boot partition becomes the `techniker` password; the file is erased. |
| `console-access.conf` | `/etc/security/thermoctl-console-access.conf` | pam_access, used by `/etc/pam.d/login` and `/etc/pam.d/su`: the `techniker` password works on `ttyGS0`, `ttyAMA0`, `ttyAMA10` and `ttyS0` only, also for `su techniker`. |
| `console/` (own README) | `/usr/local/bin/thermoctl-console`, `/etc/profile.d/thermoctl-console.sh`, `/etc/sudoers.d/thermoctl-console` | The technician's login lands in a guided menu (status, network, fleet pairing, services, logs, factory reset, reboot) with an unprivileged shell as emergency exit. |

On the Pi target, step 4b also adds `dtoverlay=dwc2,dr_mode=peripheral` and
`enable_uart=1` to `config.txt` and `console=serial0,115200` to `cmdline.txt`.
The serial console on `ttyGS0` (USB-C) is always there; the GPIO UART only
where the carrier board brings it out. An x86 (amd64) box has no USB device
controller, so neither gadget nor SSH: step 4b enables a login on `ttyS0`
there instead.

## Connecting

1. Laptop to the gateway's USB-C port. It appears as a USB network adapter
   (NCM; Linux, macOS and Windows 11 need no driver) and as a serial port.
2. Nothing to configure: with its usual "automatic (DHCP)" setting the laptop
   gets an address from `172.30.7.0/28`. It gets no default gateway and no DNS
   server, so its own internet connection stays as it is.
3. `ssh -i <key> techniker@172.30.7.1` with a certificate signed by the
   technician CA for the principal `techniker`
   (`ssh-keygen -s ca -I <name> -n techniker -V +8h <key>.pub`).

Without internet the certificate is still checked: sshd reads the CA's
public key from `/etc/ssh/thermoctl-technician-ca.pub`. That file is
deposited at preparation time and is **not** shipped in the image; until it
exists no login is accepted (fail closed). The CA's private key never goes
onto a device.

### Why `172.30.7.0/28`

A `/28` (14 addresses) out of the private class B space `172.16.0.0/12` (owner,
2026-12-07), the gateway as `.1`. It stays clear of the dongle link
`172.16.0.0/16` and the panel network `172.20.0.0/28` (specification 19.3), of
AWS's default VPC `172.31.0.0/16`, and of Azure's and Google's `10.x`
defaults. Docker's default pool does cover `172.17`-`172.31`, but it hands out
`/16`s from the bottom (this one would be the thirteenth network after
`docker0`) and skips a range that already has a route on the host; on a laptop
that does use `172.30.0.0/16`, the more specific `/28` wins for these sixteen
addresses.

## Emergency key

Project owner, 2026-12-01, board question EA358503: "Notschlüssel je
Gerät, versiegelt im Kasten (nur USB-C/Konsole)".

1. The flash tool (`tools/flash_image.py flash` or the TUI) generates a new
   key for every device it writes, six groups of four characters
   (`k7m2-9xqd-...`, about 119 bits; the dashes belong to it), and shows it
   once. Write it on the sheet and seal the sheet in the enclosure.
2. Only a salted SHA-512-crypt hash goes onto the boot partition
   (`thermoctl/emergency-key.sha512`). On first boot
   `thermoctl-firstboot-emergency-key` makes it the `techniker` password and
   erases the file. The image itself carries no key and no hash.
3. The key opens a login only on a serial console: the USB-C gadget's
   `ttyGS0` or a UART (pam_access in `/etc/pam.d/login`). SSH stays
   certificate-only, and Ethernet stays closed.

Without the key (a device written before this change, or the sheet is lost)
the console shows a login prompt that accepts no password; the device is
then reachable only with a technician certificate.

## Remote: the restricted maintenance shell

Project owner, 2026-12-03, question 9a (card 068303EB). Not a login and not
part of the on-site access above, which stays exactly as it is: no inbound
port, no SSH from afar, nothing here opens Ethernet.

Remotely, a technician gets a **restricted shell** through thermoctl-fleet-mcp
(specification section 7, "Maintenance access", "Restricted shell"; section
21.4): a shell grant of its own in Fleet, at most one hour, signed outside the
fleet web service and checked by the agent; one command per call, at most 15
seconds, over the agent's outbound channel. On the device
(`image/common/shell/`, installed by `install.sh` step 4c):

| File | On the device | Purpose |
|---|---|---|
| `sysusers-thermoctl-shell.conf` | `/etc/sysusers.d/thermoctl-shell.conf` | Account `thermoctl-wartung`: no password, no login shell, no group (not `docker`, `adm`, `systemd-journal`); group `thermoctl-agent` (gid 10002) for the socket. |
| `thermoctl-shell.socket` + `thermoctl-shell@.service` | `/etc/systemd/system/` | One unit per command, started by the agent through `/run/thermoctl-shell/shell.sock` (group `thermoctl-agent` only). Tenant data, secrets, container configs, Wi-Fi profiles, journal, boot partition, WireGuard and SSH keys, system D-Bus inaccessible; system read-only; own network namespace with only `lo`; everything in the unit's cgroup killed at the end. |
| `thermoctl-shell-run` | `/usr/local/bin/` | Runs the one command with `timeout`, caps the output at 32 KiB, appends the exit code; does not wait for children that left the process group. |
| `thermoctl-shell-hilfe` + `thermoctl-shell.sudoers` | `/usr/local/bin/`, `/etc/sudoers.d/thermoctl-shell` | The only sudo right: `thermoctl-shell-hilfe dienste` (container states). |
| `tmpfiles-thermoctl-shell.conf` | `/etc/tmpfiles.d/` | Creates `/run/thermoctl-shell` before the agent container mounts it. |

`tests/test_image_shell.py` checks the files, `tests/test_shell_e2e.py` (CI
job `shell-e2e`, root on a systemd host) checks on a real system that the
account cannot read database, keys, Wi-Fi profile or journal and that every
command ends.

## Open

- Waveshare CM5-IO-WIRELESS-BASE: the documentation states USB OTG/slave
  mode on the Type-C port, which is also the 5 V power input. Not yet
  measured on a sample: behaviour when the board runs from the DC jack while
  a laptop is attached, and whether any of its six GPIO terminals carry the
  UART.
- Development VMs (`tools/mac-test-vm.lima.yaml`, `tools/sim`) are managed
  over their own SSH and pass `--no-access-lockdown`, which skips step 4b.
