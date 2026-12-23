#!/usr/bin/env bash
# image/common/install.sh -- the shared recipe applier (section 19.3/19.4).
#
# Turns a plain Debian 13 ("Trixie") system or rootfs, arm64 or amd64, into
# a thermoctl base station. The SAME script runs from three different
# places, by design (image/README.md, "one recipe, two targets"):
#
#   - a pi-gen custom stage (image/pi/), with ROOT=<pi-gen's rootfs stage dir>
#   - an mkosi/debos build (image/x86/), with ROOT=<that tool's build root>
#   - the Lima test VM (tools/mac-test-vm/), with ROOT=/ inside the VM itself
#
# Idempotent: every step either uses `install`/`cp -f` (always safe to
# repeat) or explicitly checks "is this already done" first (apt sources,
# systemd enablement) so that running this script a second time against the
# same root changes nothing on the second run. This matters for the test VM
# (tools/mac-test-vm/) in particular, which re-applies the recipe on every
# re-provision.
#
# Not idempotent in one sense on purpose: it always re-copies the watchdog
# binaries and configuration files, so a newer checkout always wins over
# whatever an older run left behind -- "idempotent" here means "safe to run
# again", not "a no-op after the first run".
set -euo pipefail

# ---------------------------------------------------------------------------
# Arguments / environment
# ---------------------------------------------------------------------------
#
#   --root PATH     Root of the target system (default "/"). Every path this
#                    script touches is "$ROOT/etc/...", never a bare
#                    "/etc/..." -- this is what lets the exact same script
#                    run against a chrooted pi-gen/mkosi stage directory and
#                    against a live system (ROOT=/) unmodified.
#   --arch ARCH      "arm64" or "amd64" -- the GOARCH to build the watchdog
#                    binaries for. Required unless --skip-watchdog-build is
#                    given.
#   --repo-root PATH Root of the thermoctl-fleet checkout that contains
#                    watchdog/ and this image/ directory (default: inferred
#                    from this script's own location, two directories up).
#   --skip-watchdog-build
#                    Do not invoke `go build` at all -- useful for a dry run
#                    (tests/test_image_install_sh.py) or when the three
#                    binaries were already built and placed at
#                    "$ROOT/usr/local/bin/" by some earlier step.
#   --skip-apt       Do not call `apt-get` at all (dry run / tests, or a
#                    non-Debian host this script is only being linted on).
#   --no-access-lockdown
#                    Development VMs only (tools/mac-test-vm.lima.yaml):
#                    skip step 4b, the technician-access lockdown (firewall
#                    default drop, sshd on the USB-C gadget only). Those VMs
#                    are managed over their own SSH, which the lockdown
#                    would cut off at the next boot. Never for a real image.
#
# Must be run as root (or under `chroot`/`systemd-nspawn` as root) for every
# step except --skip-apt --skip-watchdog-build, which only copies files and
# can therefore run unprivileged purely for a dry-run verification.

ROOT="/"
ARCH=""
REPO_ROOT=""
SKIP_WATCHDOG_BUILD=0
SKIP_APT=0
ACCESS_LOCKDOWN=1
# Digest of the agent image shipped in this image (section 22.5), for the
# pre-set watchdog state file. Also read from THERMOCTL_AGENT_DIGEST.
AGENT_DIGEST="${THERMOCTL_AGENT_DIGEST:-}"

usage() {
  cat <<'EOF'
Usage: install.sh --arch {arm64|amd64} [--root PATH] [--repo-root PATH]
                   [--skip-watchdog-build] [--skip-apt]
                   [--agent-digest sha256:<64 hex>] [--no-access-lockdown]
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --root)
      ROOT="$2"
      shift 2
      ;;
    --arch)
      ARCH="$2"
      shift 2
      ;;
    --repo-root)
      REPO_ROOT="$2"
      shift 2
      ;;
    --skip-watchdog-build)
      SKIP_WATCHDOG_BUILD=1
      shift
      ;;
    --skip-apt)
      SKIP_APT=1
      shift
      ;;
    --no-access-lockdown)
      ACCESS_LOCKDOWN=0
      shift
      ;;
    --agent-digest)
      if [ $# -lt 2 ]; then
        echo "install.sh: --agent-digest needs a value" >&2
        usage >&2
        exit 2
      fi
      AGENT_DIGEST="$2"
      shift 2
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "install.sh: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ "$SKIP_WATCHDOG_BUILD" -eq 0 ] && [ -z "$ARCH" ]; then
  echo "install.sh: --arch is required unless --skip-watchdog-build is given" >&2
  exit 2
fi
if [ -n "$ARCH" ] && [ "$ARCH" != "arm64" ] && [ "$ARCH" != "amd64" ]; then
  echo "install.sh: --arch must be 'arm64' or 'amd64', got: $ARCH" >&2
  exit 2
fi

if [ -n "$AGENT_DIGEST" ] && ! [[ "$AGENT_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "install.sh: --agent-digest must be sha256:<64 lowercase hex>, got: $AGENT_DIGEST" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)"
COMMON_DIR="$SCRIPT_DIR"
IMAGE_DIR="$(dirname -- "$COMMON_DIR")"
if [ -z "$REPO_ROOT" ]; then
  REPO_ROOT="$(dirname -- "$IMAGE_DIR")"
fi

# Strip a trailing slash from ROOT so "$ROOT/etc/..." never doubles up to
# "//etc/...", which `install`/`cp` tolerate but is worth keeping tidy.
ROOT="${ROOT%/}"
root_path() {
  # Joins ROOT with an absolute-looking path, e.g. root_path /etc/foo.
  printf '%s%s' "$ROOT" "$1"
}

echo "install.sh: applying the thermoctl base-station recipe to ROOT=${ROOT:-/}" >&2

# ---------------------------------------------------------------------------
# 1. Watchdog binaries (CLAUDE.md principle 6: Go, static, no deps)
# ---------------------------------------------------------------------------

WATCHDOG_SRC="$REPO_ROOT/watchdog"
BIN_DIR="$(root_path /usr/local/bin)"
install -d -m 0755 "$BIN_DIR"

if [ "$SKIP_WATCHDOG_BUILD" -eq 0 ]; then
  if ! command -v go >/dev/null 2>&1; then
    echo "install.sh: --arch given but 'go' is not on PATH" >&2
    exit 1
  fi
  echo "install.sh: building watchdog binaries for linux/$ARCH" >&2
  # CGO_ENABLED=0: statically linked, per CLAUDE.md principle 6 and
  # watchdog/README.md -- no libc dependency on the target, which also
  # happens to be what makes cross-compiling from macOS for linux/$ARCH
  # work with nothing more than the host's own Go toolchain.
  #
  # GOCACHE must be set explicitly: discovered running this exact script
  # as a Lima "mode: system" provisioning script (tools/mac-test-vm),
  # which execs as root with NO environment at all -- not even $HOME --
  # so `go build`'s own "$HOME/.cache/go-build" default has nothing to
  # fall back to and fails outright ("build cache is required ... GOCACHE
  # is not defined and neither $XDG_CACHE_HOME nor $HOME are defined").
  # The real pi-gen/mkosi chroot build steps (image/pi/, image/x86/) can
  # plausibly hit the exact same bare-root-environment gap, so this is
  # fixed here once rather than in each of the three callers. A
  # subdirectory of $BIN_DIR's own parent is already guaranteed writable
  # by this point (install -d above), so it needs no separate creation.
  export GOCACHE="${GOCACHE:-$(root_path /var/cache/thermoctl-watchdog-gocache)}"
  mkdir -p "$GOCACHE"
  (
    cd "$WATCHDOG_SRC"
    GOOS=linux GOARCH="$ARCH" CGO_ENABLED=0 go build -trimpath \
      -o "$BIN_DIR/thermoctl-watchdog" .
    GOOS=linux GOARCH="$ARCH" CGO_ENABLED=0 go build -trimpath \
      -o "$BIN_DIR/thermoctl-leds" ./cmd/thermoctl-leds
    GOOS=linux GOARCH="$ARCH" CGO_ENABLED=0 go build -trimpath \
      -o "$BIN_DIR/thermoctl-restore-mover" ./cmd/thermoctl-restore-mover
  )
  chmod 0755 "$BIN_DIR/thermoctl-watchdog" "$BIN_DIR/thermoctl-leds" \
    "$BIN_DIR/thermoctl-restore-mover"
else
  echo "install.sh: --skip-watchdog-build given, not invoking go build" >&2
fi

# ---------------------------------------------------------------------------
# 2. systemd units (copied from next to their own code, image/common/README.md)
# ---------------------------------------------------------------------------

UNIT_DIR="$(root_path /etc/systemd/system)"
install -d -m 0755 "$UNIT_DIR"
install -m 0644 "$WATCHDOG_SRC/thermoctl-watchdog.service" "$UNIT_DIR/"
install -m 0644 "$WATCHDOG_SRC/cmd/thermoctl-restore-mover/thermoctl-restore-mover.service" \
  "$UNIT_DIR/"
install -m 0644 "$WATCHDOG_SRC/cmd/thermoctl-restore-mover/thermoctl-restore-mover.path" \
  "$UNIT_DIR/"
install -m 0755 "$COMMON_DIR/firstboot-wifi.sh" "$BIN_DIR/thermoctl-firstboot-wifi"
install -m 0644 "$COMMON_DIR/thermoctl-firstboot-wifi.service" "$UNIT_DIR/"
# thermoctl itself and the agent's thermoctl token (card 8ACFE50A,
# image/common/thermoctl/).
install -m 0755 "$COMMON_DIR/thermoctl/thermoctl-start.sh" "$BIN_DIR/thermoctl-start"
install -m 0755 "$COMMON_DIR/thermoctl/thermoctl-agent-token.sh" "$BIN_DIR/thermoctl-agent-token"
install -m 0644 "$COMMON_DIR/thermoctl/thermoctl.service" "$UNIT_DIR/"
install -m 0644 "$COMMON_DIR/thermoctl/thermoctl-agent-token.service" "$UNIT_DIR/"
install -m 0644 "$COMMON_DIR/thermoctl/thermoctl-agent-token.timer" "$UNIT_DIR/"

# The status-LED unit only applies to the Pi target (image/x86/README.md:
# "a mini PC has no 40-pin header" -- deliberately not installed there).
if [ "$ARCH" = "arm64" ] || [ "$SKIP_WATCHDOG_BUILD" -eq 1 ]; then
  install -m 0644 "$WATCHDOG_SRC/cmd/thermoctl-leds/thermoctl-leds.service" "$UNIT_DIR/"
fi

# ---------------------------------------------------------------------------
# 3. Docker's official apt repository + packages.txt
#    (image/common/README.md, "Docker's official apt repository" -- exact
#    step order is binding, see that section for the full reasoning)
# ---------------------------------------------------------------------------

APT_LIST_DIR="$(root_path /etc/apt/sources.list.d)"
APT_PREF_DIR="$(root_path /etc/apt/preferences.d)"
APT_KEYRING_DIR="$(root_path /etc/apt/keyrings)"
install -d -m 0755 "$APT_LIST_DIR" "$APT_PREF_DIR" "$APT_KEYRING_DIR"

if [ "$SKIP_APT" -eq 0 ]; then
  # Step 1: ca-certificates first (needed for the HTTPS fetch below).
  if [ "$ROOT" = "" ]; then
    apt-get update
    apt-get install -y --no-install-recommends ca-certificates
  else
    chroot "$ROOT" apt-get update
    chroot "$ROOT" apt-get install -y --no-install-recommends ca-certificates
  fi

  # Step 2: fetch + fingerprint-verify Docker's signing key.
  DOCKER_KEYRING_PATH="$(root_path /etc/apt/keyrings/docker.asc)" \
    "$COMMON_DIR/apt/fetch-docker-key.sh"

  # Step 3: repo definition + pinning.
  install -m 0644 "$COMMON_DIR/apt/docker.sources" "$APT_LIST_DIR/docker.sources"
  install -m 0644 "$COMMON_DIR/apt/preferences.d/docker" "$APT_PREF_DIR/docker"

  # The rest of packages.txt (everything but comments/blank lines) --
  # plain grep/sed, not tools/check_image_config.py, since this script must
  # also run inside a minimal chroot that has no Python at all yet.
  mapfile -t ALL_PACKAGES < <(grep -v -E '^\s*(#|$)' "$COMMON_DIR/packages.txt" | sed -E 's/\s+$//')
  DOCKER_REPO_PACKAGES=(docker-ce docker-ce-cli containerd.io docker-compose-plugin)
  REST_PACKAGES=()
  for pkg in "${ALL_PACKAGES[@]}"; do
    is_docker_repo_pkg=0
    for docker_pkg in "${DOCKER_REPO_PACKAGES[@]}"; do
      if [ "$pkg" = "$docker_pkg" ]; then
        is_docker_repo_pkg=1
        break
      fi
    done
    if [ "$is_docker_repo_pkg" -eq 0 ]; then
      REST_PACKAGES+=("$pkg")
    fi
  done

  # Step 4/5: update, install the four Docker-repo packages only.
  if [ "$ROOT" = "" ]; then
    apt-get update
    apt-get install -y --no-install-recommends "${DOCKER_REPO_PACKAGES[@]}"
    # Step 6: the rest of packages.txt, from Debian's own archive.
    apt-get install -y --no-install-recommends "${REST_PACKAGES[@]}"
  else
    chroot "$ROOT" apt-get update
    chroot "$ROOT" apt-get install -y --no-install-recommends "${DOCKER_REPO_PACKAGES[@]}"
    chroot "$ROOT" apt-get install -y --no-install-recommends "${REST_PACKAGES[@]}"
  fi
else
  echo "install.sh: --skip-apt given, not invoking apt-get" >&2
fi

# ---------------------------------------------------------------------------
# 4. udev rule, unattended-upgrades, tmpfiles.d
# ---------------------------------------------------------------------------

install -d -m 0755 "$(root_path /etc/udev/rules.d)"
install -m 0644 "$COMMON_DIR/udev/99-zigbee-stick.rules" \
  "$(root_path /etc/udev/rules.d)/99-zigbee-stick.rules"
install -m 0644 "$COMMON_DIR/udev/98-thermoctl-leds.rules" \
  "$(root_path /etc/udev/rules.d)/98-thermoctl-leds.rules"

install -d -m 0755 "$(root_path /etc/apt/apt.conf.d)"
install -m 0644 "$COMMON_DIR/unattended-upgrades/50unattended-upgrades" \
  "$(root_path /etc/apt/apt.conf.d)/50unattended-upgrades"
install -m 0644 "$COMMON_DIR/unattended-upgrades/20auto-upgrades" \
  "$(root_path /etc/apt/apt.conf.d)/20auto-upgrades"

install -d -m 0755 "$(root_path /etc/tmpfiles.d)"
install -m 0644 "$COMMON_DIR/tmpfiles.d/thermoctl-agent.conf" \
  "$(root_path /etc/tmpfiles.d)/thermoctl-agent.conf"
install -m 0644 "$COMMON_DIR/tmpfiles.d/thermoctl-restore-mover.conf" \
  "$(root_path /etc/tmpfiles.d)/thermoctl-restore-mover.conf"

# Applies the two files above immediately, not just at the NEXT boot.
# On a real image build this step is a no-op in practice (nothing has
# booted the freshly built rootfs yet, so systemd-tmpfiles-setup.service
# creates both directories correctly the first time it ever boots for
# real) -- but discovered to matter for real by tools/mac-test-vm: that
# VM has ALREADY booted (systemd-tmpfiles-setup.service already ran, for
# a boot that had no thermoctl-agent.conf yet) by the time this
# provisioning script places these two files, and Docker itself silently
# auto-creates a *root-owned* /run/thermoctl-agent the first time
# agent-compose.yml's bind mount references it, which the agent (running
# as unprivileged uid 10002) then cannot write into at all
# (`PermissionError: [Errno 13] Permission denied`, found by actually
# running the agent's own run loop end to end). `systemctl` is guarded
# the same way the "enable the units" step below already is (unavailable
# or --skip-apt): systemd-tmpfiles-setup.service already covers a real
# first boot regardless, this call only closes the gap for a system that
# provisions after it has already booted once.
if [ -z "$ROOT" ] && command -v systemd-tmpfiles >/dev/null 2>&1 && [ "$SKIP_APT" -eq 0 ]; then
  systemd-tmpfiles --create \
    "$(root_path /etc/tmpfiles.d)/thermoctl-agent.conf" \
    "$(root_path /etc/tmpfiles.d)/thermoctl-restore-mover.conf"
fi

# The service users of the watchdog (sim finding F40) and the status LEDs.
install -d -m 0755 "$(root_path /etc/sysusers.d)"
for account in thermoctl-watchdog thermoctl-leds; do
  install -m 0644 "$COMMON_DIR/sysusers.d/$account.conf" "$(root_path /etc/sysusers.d)/$account.conf"
done
# Create it now (idempotent), not only at the next boot -- same reasoning
# as the tmpfiles call above. Needs root; under a dry run the file above
# is the whole result.
if [ "$(id -u)" -eq 0 ] && [ "$SKIP_APT" -eq 0 ] && command -v systemd-sysusers >/dev/null 2>&1; then
  if [ -z "$ROOT" ]; then
    systemd-sysusers "$(root_path /etc/sysusers.d)/thermoctl-watchdog.conf" \
      "$(root_path /etc/sysusers.d)/thermoctl-leds.conf"
  else
    # No file argument under --root: systemd-sysusers resolves paths inside
    # the root itself, so root_path here could double the prefix. It reads
    # <root>/etc/sysusers.d/ (idempotent).
    systemd-sysusers --root="$ROOT"
  fi
fi

# ---------------------------------------------------------------------------
# 4b. Technician access: USB-C gadget and console only
#     (image/common/technician/README.md; project owner, 2026-12-01,
#     board question 763F0B77). Enabled with plain symlinks rather than
#     `systemctl enable`, so the result is the same in a chroot, on a live
#     system and in a dry run.
# ---------------------------------------------------------------------------

TECH_DIR="$COMMON_DIR/technician"
enable_unit() {
  # enable_unit <target>.wants <unit name> <unit file path on the target>
  install -d -m 0755 "$UNIT_DIR/$1"
  ln -sfn "$3" "$UNIT_DIR/$1/$2"
}

mask_unit() {
  install -d -m 0755 "$UNIT_DIR"
  ln -sfn /dev/null "$UNIT_DIR/$1"
}

if [ "$ACCESS_LOCKDOWN" -eq 1 ]; then
  # Own unit, own file: Debian's nftables.service flushes the whole ruleset
  # on stop/restart (also on a package upgrade), which would drop Docker's
  # tables and open the input filter; it is masked.
  install -d -m 0755 "$(root_path /etc/thermoctl)"
  install -m 0644 "$TECH_DIR/nftables.conf" "$(root_path /etc/thermoctl/nftables.conf)"
  install -m 0644 "$TECH_DIR/thermoctl-firewall.service" "$UNIT_DIR/"
  enable_unit sysinit.target.wants thermoctl-firewall.service \
    /etc/systemd/system/thermoctl-firewall.service
  mask_unit nftables.service

  # pi-gen's export step enables the first-boot user wizard after this stage. Without a
  # preset user it waits on tty8 for ever, and a screen plus keyboard would be enough to
  # create a login that bypasses the technician access. A mask outlives that `enable`.
  mask_unit userconfig.service

  install -m 0755 "$TECH_DIR/thermoctl-usb-gadget.sh" "$BIN_DIR/thermoctl-usb-gadget"
  install -m 0644 "$TECH_DIR/thermoctl-usb-gadget.service" "$UNIT_DIR/"
  enable_unit multi-user.target.wants thermoctl-usb-gadget.service \
    /etc/systemd/system/thermoctl-usb-gadget.service
  # DHCP for the laptop on the gadget, and on no other interface.
  install -m 0644 "$TECH_DIR/dnsmasq-usb.conf" "$(root_path /etc/thermoctl/dnsmasq-usb.conf)"
  install -m 0644 "$TECH_DIR/thermoctl-usb-dhcp.service" "$UNIT_DIR/"
  enable_unit multi-user.target.wants thermoctl-usb-dhcp.service \
    /etc/systemd/system/thermoctl-usb-dhcp.service
  enable_unit getty.target.wants serial-getty@ttyGS0.service /lib/systemd/system/serial-getty@.service
  # x86 has no USB device controller (no gadget, no SSH): its serial port
  # is the technician's access. On the Pi console=serial0 brings the getty.
  if [ "$ARCH" = "amd64" ]; then
    enable_unit getty.target.wants serial-getty@ttyS0.service /lib/systemd/system/serial-getty@.service
    # Many x86 boxes have no UART behind /dev/ttyS0: without this drop-in the
    # getty waits 90 s for the device, fails, and the system is "degraded".
    install -d -m 0755 "$UNIT_DIR/serial-getty@ttyS0.service.d"
    install -m 0644 "$TECH_DIR/serial-getty-ttys0-optional.conf" \
      "$UNIT_DIR/serial-getty@ttyS0.service.d/10-thermoctl-optional-port.conf"
  fi

  install -d -m 0755 "$(root_path /etc/ssh/sshd_config.d)" "$UNIT_DIR/ssh.service.d"
  install -m 0644 "$TECH_DIR/sshd-technician.conf" \
    "$(root_path /etc/ssh/sshd_config.d)/10-thermoctl-technician.conf"
  install -m 0644 "$TECH_DIR/ssh-after-gadget.conf" "$UNIT_DIR/ssh.service.d/10-thermoctl-usb-gadget.conf"
  # pi-gen disables ssh.service unless ENABLE_SSH is set; here it is wanted,
  # bound to the gadget address by the two files above.
  enable_unit multi-user.target.wants ssh.service /lib/systemd/system/ssh.service
  # Socket activation would listen on port 22 independent of the gadget.
  mask_unit ssh.socket
  # Debian 13's systemd-ssh-generator would hand sshd to AF_UNIX/AF_VSOCK
  # sockets, past ListenAddress and the firewall. A symlink to /dev/null in
  # /etc/systemd/system-generators is the documented way to switch a
  # generator off (no kernel command line needed).
  install -d -m 0755 "$(root_path /etc/systemd/system-generators)"
  ln -sfn /dev/null "$(root_path /etc/systemd/system-generators)/systemd-ssh-generator"

  install -d -m 0755 "$(root_path /etc/ssh/thermoctl-principals)"
  printf 'techniker\n' >"$(root_path /etc/ssh/thermoctl-principals)/techniker"
  chmod 0644 "$(root_path /etc/ssh/thermoctl-principals)/techniker"
  install -m 0644 "$TECH_DIR/sysusers-technician.conf" \
    "$(root_path /etc/sysusers.d)/thermoctl-technician.conf"
  install -m 0644 "$TECH_DIR/tmpfiles-technician.conf" \
    "$(root_path /etc/tmpfiles.d)/thermoctl-technician.conf"

  # Per-device emergency key (board question EA358503): the flash tool puts
  # its hash on the boot partition, this unit sets it once as the techniker
  # password, and pam_access accepts that password on serial consoles only.
  install -m 0755 "$TECH_DIR/thermoctl-firstboot-emergency-key.sh" \
    "$BIN_DIR/thermoctl-firstboot-emergency-key"
  install -m 0644 "$TECH_DIR/thermoctl-firstboot-emergency-key.service" "$UNIT_DIR/"
  enable_unit multi-user.target.wants thermoctl-firstboot-emergency-key.service \
    /etc/systemd/system/thermoctl-firstboot-emergency-key.service
  install -d -m 0755 "$(root_path /etc/security)"
  install -m 0644 "$TECH_DIR/console-access.conf" \
    "$(root_path /etc/security)/thermoctl-console-access.conf"
  # login is the console prompt; su lets any session switch user with a
  # password (su-l includes su). Both check the tty the key is typed on.
  # A missing PAM file means that way in does not exist (closed).
  PAM_ACCESS_LINE="account required pam_access.so accessfile=/etc/security/thermoctl-console-access.conf"
  for pam_service in login su; do
    pam_file="$(root_path "/etc/pam.d/$pam_service")"
    if [ -f "$pam_file" ] && ! grep -qxF "$PAM_ACCESS_LINE" "$pam_file"; then
      awk -v line="$PAM_ACCESS_LINE" '
        !done && $0 == "@include common-account" { print line; done = 1 }
        { print }
        END { if (!done) print line }
      ' "$pam_file" >"$pam_file.thermoctl-new"
      chmod 0644 "$pam_file.thermoctl-new"
      mv -- "$pam_file.thermoctl-new" "$pam_file"
    fi
  done

  # Guided console menu (image/common/console/README.md): the technician's
  # interactive login is handed to it by /etc/profile.d; it runs as root
  # through one sudoers rule (sudo ignores a sudoers file that is not 0440).
  CONSOLE_DIR="$COMMON_DIR/console"
  install -m 0755 "$CONSOLE_DIR/thermoctl-console.sh" "$BIN_DIR/thermoctl-console"
  install -d -m 0755 "$(root_path /etc/profile.d)"
  install -m 0644 "$CONSOLE_DIR/thermoctl-console-profile.sh" \
    "$(root_path /etc/profile.d)/thermoctl-console.sh"
  install -d -m 0755 "$(root_path /etc/sudoers.d)"
  install -m 0440 "$CONSOLE_DIR/thermoctl-console.sudoers" \
    "$(root_path /etc/sudoers.d)/thermoctl-console"

  install -d -m 0755 "$(root_path /etc/NetworkManager/conf.d)"
  install -m 0644 "$TECH_DIR/networkmanager-usb-gadget.conf" \
    "$(root_path /etc/NetworkManager/conf.d)/90-thermoctl-usb-gadget.conf"

  # Pi only: USB-C in device mode (dwc2 peripheral) and the GPIO UART as a
  # second console where the carrier board brings it out. pi-gen has
  # already written both files by the time this stage runs.
  PI_CONFIG="$(root_path /boot/firmware/config.txt)"
  PI_CMDLINE="$(root_path /boot/firmware/cmdline.txt)"
  if [ "$ARCH" = "arm64" ] && [ -f "$PI_CONFIG" ]; then
    for setting in "dtoverlay=dwc2,dr_mode=peripheral" "enable_uart=1"; do
      grep -qxF "$setting" "$PI_CONFIG" || printf '%s\n' "$setting" >>"$PI_CONFIG"
    done
  fi
  if [ "$ARCH" = "arm64" ] && [ -f "$PI_CMDLINE" ]; then
    cmdline="$(tr -d '\n' <"$PI_CMDLINE")"
    case " $cmdline " in
      *" console=serial0,115200 "*) ;;
      *) printf 'console=serial0,115200 %s\n' "$cmdline" >"$PI_CMDLINE" ;;
    esac
  fi
else
  echo "install.sh: --no-access-lockdown given, technician-access lockdown NOT installed (development VM only)" >&2
fi

# ---------------------------------------------------------------------------
# 4c. Restricted maintenance shell (card 068303EB; project owner,
#     2026-12-03, question 9; image/common/technician/README.md, "Remote:
#     restricted shell"). Account without root, local socket for the agent
#     only, sandboxed unit. Independent of 4b: it opens no inbound port, so a
#     development VM gets it too.
# ---------------------------------------------------------------------------

SHELL_SRC="$COMMON_DIR/shell"
install -m 0644 "$SHELL_SRC/thermoctl-shell.socket" "$UNIT_DIR/thermoctl-shell.socket"
install -m 0644 "$SHELL_SRC/thermoctl-shell@.service" "$UNIT_DIR/thermoctl-shell@.service"
enable_unit sockets.target.wants thermoctl-shell.socket /etc/systemd/system/thermoctl-shell.socket

# First boot (card E66885D2): load the shipped container images, then register
# with Fleet. Both do nothing on later boots.
for first_boot in preload register; do
  install -m 0644 "$COMMON_DIR/thermoctl/thermoctl-$first_boot.service" "$UNIT_DIR/"
  enable_unit multi-user.target.wants "thermoctl-$first_boot.service" \
    "/etc/systemd/system/thermoctl-$first_boot.service"
done
install -m 0755 "$COMMON_DIR/thermoctl/thermoctl-preload.sh" "$BIN_DIR/thermoctl-preload"
install -m 0755 "$COMMON_DIR/thermoctl/thermoctl-register.py" "$BIN_DIR/thermoctl-register"
install -m 0755 "$SHELL_SRC/thermoctl-shell-run" "$BIN_DIR/thermoctl-shell-run"
install -m 0755 "$SHELL_SRC/thermoctl-shell-hilfe" "$BIN_DIR/thermoctl-shell-hilfe"
install -d -m 0755 "$(root_path /etc/sudoers.d)"
install -m 0440 "$SHELL_SRC/thermoctl-shell.sudoers" "$(root_path /etc/sudoers.d)/thermoctl-shell"
install -m 0644 "$SHELL_SRC/sysusers-thermoctl-shell.conf" \
  "$(root_path /etc/sysusers.d)/thermoctl-shell.conf"
install -m 0644 "$SHELL_SRC/tmpfiles-thermoctl-shell.conf" \
  "$(root_path /etc/tmpfiles.d)/thermoctl-shell.conf"
# The account now, not only at the next boot -- same guard as the watchdog's
# account in step 4; the socket directory comes from tmpfiles at boot.
if [ "$(id -u)" -eq 0 ] && [ "$SKIP_APT" -eq 0 ] && command -v systemd-sysusers >/dev/null 2>&1; then
  if [ -z "$ROOT" ]; then
    systemd-sysusers "$(root_path /etc/sysusers.d)/thermoctl-shell.conf"
    if command -v systemd-tmpfiles >/dev/null 2>&1; then
      systemd-tmpfiles --create "$(root_path /etc/tmpfiles.d)/thermoctl-shell.conf"
    fi
  else
    systemd-sysusers --root="$ROOT"
  fi
fi

# ---------------------------------------------------------------------------
# 5. Agent compose file + registration template + backup-recipients dir
#    (image/common/README.md's table)
# ---------------------------------------------------------------------------

install -d -m 0755 "$(root_path /etc/thermoctl-agent)"
install -m 0644 "$COMMON_DIR/agent-compose.yml" \
  "$(root_path /etc/thermoctl-agent)/compose.yml"

# The boot partition template -- both pi/ (FAT32 under /boot/firmware) and
# x86/ (the EFI system partition, mounted at /boot/firmware too -- see
# image/README.md's "Boot partition path" and image/x86/mkosi.repart/
# 00-esp.conf) use the exact same path, so this script follows the same
# path on both targets unconditionally. The preparation tool
# (tools/flash_image.py, section 19.5) overwrites this file with real
# values when an image is actually flashed -- this is only the empty
# placeholder shipped in the image itself.
install -d -m 0755 "$(root_path /boot/firmware/thermoctl)"
if [ ! -f "$(root_path /boot/firmware/agent-registration.json)" ]; then
  install -m 0644 "$COMMON_DIR/agent-registration.empty.json" \
    "$(root_path /boot/firmware/agent-registration.json)"
fi

# ---------------------------------------------------------------------------
# 6. Directories/ownership the agent container's bind mounts need to exist
#    (image/common/README.md, "What else belongs in both images")
# ---------------------------------------------------------------------------

# uid/gid 10002: docker/Dockerfile.agent's pinned "agent" user/group.
# Ownership can only actually be set while running as root (a real image
# build, under `chroot`/`systemd-nspawn` as root) -- skipped, not fatal,
# under an unprivileged dry run (tests/test_image_install_sh.py), so this
# script's own verifiable behaviour does not require root just to prove
# the file layout is right.
if [ "$(id -u)" -eq 0 ]; then
  install -d -m 0755 -o 10002 -g 10002 "$(root_path /var/lib/thermoctl-watchdog)"
  install -d -m 0755 -o 10002 -g 10002 "$(root_path /var/lib/thermoctl-agent)"
else
  install -d -m 0755 "$(root_path /var/lib/thermoctl-watchdog)"
  install -d -m 0755 "$(root_path /var/lib/thermoctl-agent)"
  echo "install.sh: not running as root, skipping chown of uid/gid 10002 directories" >&2
fi
install -d -m 0755 "$(root_path /var/lib/thermoctl-restore-mover)"
install -d -m 0755 "$(root_path /run/thermoctl-agent)"
# thermoctl's data directory (its container's /data, card 8ACFE50A). Root
# here; thermoctl's own entrypoint hands it to its uid 10001 at start.
install -d -m 0755 "$(root_path /var/lib/thermoctl)"

# Section 22.5's pre-set watchdog state file: the build-time fallback
# revision (section 17, "Fallback without a proven revision"). The shipped
# agent digest is entered as both desired and proven (watchdog/state.go
# parses the lower-case keys desired/proven and rejects an empty desired,
# so without a digest no file is written -- sim finding F41).
STATE_FILE="$(root_path /var/lib/thermoctl-watchdog)/state.env"
if [ ! -f "$STATE_FILE" ]; then
  if [ -n "$AGENT_DIGEST" ]; then
    cat >"$STATE_FILE" <<EOF
# Pre-set by image/common/install.sh at image-build time (section 22.5).
# Overwritten by the agent at runtime once a real revision is reconciled.
desired=$AGENT_DIGEST
proven=$AGENT_DIGEST
EOF
    if [ "$(id -u)" -eq 0 ]; then
      chown 10002:10002 "$STATE_FILE"
    fi
    chmod 0644 "$STATE_FILE"
  else
    echo "install.sh: no --agent-digest/THERMOCTL_AGENT_DIGEST given, NOT writing the watchdog state file" >&2
  fi
fi

# /etc/thermoctl-agent/.env with DOCKER_GID -- must run after docker-ce is
# installed (step 3 above), since that package is what creates the "docker"
# group in the first place. Skipped entirely under --skip-apt (no "docker"
# group to read in a dry run).
ENV_FILE="$(root_path /etc/thermoctl-agent)/.env"
if [ "$SKIP_APT" -eq 0 ]; then
  if [ "$ROOT" = "" ]; then
    DOCKER_GID="$(getent group docker | cut -d: -f3)"
  else
    DOCKER_GID="$(chroot "$ROOT" getent group docker | cut -d: -f3)"
  fi
  install -m 0644 /dev/null "$ENV_FILE"
  printf 'DOCKER_GID=%s\n' "$DOCKER_GID" >"$ENV_FILE"
else
  echo "install.sh: --skip-apt given, not writing DOCKER_GID into $ENV_FILE" >&2
fi

# ---------------------------------------------------------------------------
# 7. Enable the units (idempotent: `systemctl enable` is a no-op if already
#    enabled; skipped entirely when systemctl cannot actually act, e.g. in
#    an offline pi-gen/mkosi chroot with no running systemd, or in tests).
# ---------------------------------------------------------------------------

if command -v systemctl >/dev/null 2>&1 && [ "$SKIP_APT" -eq 0 ]; then
  SYSTEMCTL_ROOT_ARGS=()
  if [ -n "$ROOT" ]; then
    SYSTEMCTL_ROOT_ARGS=(--root "$ROOT")
  fi
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable thermoctl-watchdog.service
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable thermoctl-restore-mover.path
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable NetworkManager.service
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable thermoctl-firstboot-wifi.service
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable thermoctl.service
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable thermoctl-agent-token.timer
  if [ "$ARCH" = "arm64" ] || [ "$SKIP_WATCHDOG_BUILD" -eq 1 ]; then
    systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable thermoctl-leds.service || true
  fi
  # Enable the hardware watchdog + unattended-upgrades themselves (section
  # 19.3: "enabled, not just installed").
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable watchdog.service || true
  systemctl "${SYSTEMCTL_ROOT_ARGS[@]}" enable unattended-upgrades.service || true
else
  echo "install.sh: systemctl unavailable or --skip-apt given, not enabling units" >&2
fi

echo "install.sh: done." >&2
