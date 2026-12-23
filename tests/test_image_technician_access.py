"""Technician access on the base station: USB-C gadget and console only.

Decision of the project owner (2026-12-01, board question 763F0B77): a
technician reaches the gateway only through the USB-C gadget (network and
serial console over the same cable) or a serial console. The Ethernet port
accepts nothing inbound -- neither IPv4 nor IPv6 link-local -- and sshd never
listens on it. Access must work without internet, LTE or tenant Wi-Fi, and
the SSH login is an SSH certificate checked offline against a CA *public*
key on the device.

These tests run the real `image/common/install.sh` (dry run, `--skip-apt`)
and the real gadget script against a fake configfs; the sshd test feeds the
shipped drop-in to the host's real `sshd -T` so a typo or an option sshd
does not know fails here and not on a device.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "image" / "common" / "install.sh"
GADGET_SH = REPO_ROOT / "image" / "common" / "technician" / "thermoctl-usb-gadget.sh"
PACKAGES_TXT = REPO_ROOT / "image" / "common" / "packages.txt"
LIMA_YAML = REPO_ROOT / "tools" / "mac-test-vm.lima.yaml"
BASH = shutil.which("bash") or "/bin/bash"
DIGEST = "sha256:" + "b" * 64
GADGET_NET = ipaddress.ip_network("172.30.7.0/28")
GADGET_ADDRESS = "172.30.7.1"
# Fixed in the gadget's configfs (`ifname`), so a USB network adapter in host
# mode cannot claim the name the firewall and NetworkManager rely on (N3).
GADGET_IFACE = "tcgadget0"


def _install(root: Path, *extra: str, arch: str = "arm64") -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [
            BASH,
            str(INSTALL_SH),
            "--root",
            str(root),
            "--arch",
            arch,
            "--skip-apt",
            "--skip-watchdog-build",
            "--agent-digest",
            DIGEST,
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _pi_boot_files(root: Path) -> tuple[Path, Path]:
    boot = root / "boot" / "firmware"
    boot.mkdir(parents=True)
    config = boot / "config.txt"
    cmdline = boot / "cmdline.txt"
    config.write_text("# pi-gen default\narm_64bit=1\n")
    cmdline.write_text(
        "console=tty1 root=PARTUUID=1234-02 rootfstype=ext4 fsck.repair=yes rootwait\n"
    )
    return config, cmdline


@pytest.fixture
def installed(tmp_path: Path) -> Path:
    _pi_boot_files(tmp_path)
    result = _install(tmp_path)
    assert result.returncode == 0, result.stderr
    return tmp_path


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------


def test_image_installs_openssh_server_and_nftables() -> None:
    names = {
        line.strip()
        for line in PACKAGES_TXT.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert {"openssh-server", "nftables", "dnsmasq-base"} <= names
    # `dnsmasq` would bring its own enabled service: DNS and DHCP everywhere.
    assert "dnsmasq" not in names


# ---------------------------------------------------------------------------
# The technician net and its DHCP server
# ---------------------------------------------------------------------------


def test_technician_net_is_small_inside_172_16_12_and_collides_with_nothing() -> None:
    assert GADGET_NET.subnet_of(ipaddress.ip_network("172.16.0.0/12"))  # type: ignore[arg-type]
    assert GADGET_NET.prefixlen == 28
    assert ipaddress.ip_address(GADGET_ADDRESS) == next(GADGET_NET.hosts())
    taken = {
        "dongle link (specification 19.3)": "172.16.0.0/16",
        "panel network (specification 19.3)": "172.20.0.0/28",
        "Docker's docker0": "172.17.0.0/16",
        "Docker's first compose networks": "172.18.0.0/15",
        "AWS default VPC": "172.31.0.0/16",
    }
    for what, net in taken.items():
        assert not GADGET_NET.overlaps(ipaddress.ip_network(net)), what


def _dnsmasq_options(installed: Path) -> dict[str, list[str]]:
    text = (installed / "etc" / "thermoctl" / "dnsmasq-usb.conf").read_text()
    options: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            key, _, value = line.strip().partition("=")
            options.setdefault(key, []).append(value)
    return options


def test_dhcp_serves_only_the_gadget_without_router_and_dns(installed: Path) -> None:
    # The packets themselves: tests/test_technician_net_e2e.py.
    options = _dnsmasq_options(installed)
    assert options["interface"] == [GADGET_IFACE]
    # With exactly one interface this also binds the DHCP socket to the device.
    assert "bind-interfaces" in options
    assert options["port"] == ["0"]  # no DNS server at all
    # An option without a value is not sent: no default gateway, no DNS.
    assert sorted(options["dhcp-option"]) == ["option:dns-server", "option:router"]
    (lease_range,) = options["dhcp-range"]
    first, last, netmask, _ = lease_range.split(",")
    assert netmask == str(GADGET_NET.netmask)
    for address in (first, last):
        assert ipaddress.ip_address(address) in GADGET_NET
        assert address != GADGET_ADDRESS


def test_dhcp_unit_is_enabled_and_follows_the_gadget(installed: Path) -> None:
    unit_dir = installed / "etc" / "systemd" / "system"
    name = "thermoctl-usb-dhcp.service"
    assert os.readlink(unit_dir / "multi-user.target.wants" / name) == f"/etc/systemd/system/{name}"
    unit = (unit_dir / name).read_text()
    assert "Requires=thermoctl-usb-gadget.service" in unit
    assert "After=thermoctl-usb-gadget.service" in unit
    assert "--conf-file=/etc/thermoctl/dnsmasq-usb.conf" in unit


def test_no_file_of_the_image_names_the_old_technician_net() -> None:
    stale = [
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / "image").rglob("*")
        if path.is_file() and b"192.168.7." in path.read_bytes()
    ]
    assert stale == []


# ---------------------------------------------------------------------------
# Firewall: Ethernet accepts nothing inbound
# ---------------------------------------------------------------------------


def _chain(ruleset: str, name: str) -> str:
    match = re.search(r"chain " + name + r" \{(.*?)\n\t\}", ruleset, flags=re.S)
    assert match, f"chain {name} missing"
    return match.group(1)


def _rules(chain: str) -> list[str]:
    return [
        line.strip()
        for line in chain.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


RULESET = Path("etc") / "thermoctl" / "nftables.conf"


def test_firewall_drops_everything_inbound_except_the_usb_gadget(installed: Path) -> None:
    ruleset = (installed / RULESET).read_text()
    statements = [line.strip() for line in ruleset.splitlines() if not line.strip().startswith("#")]
    # Docker keeps its own nftables tables; flushing the whole ruleset at
    # boot would wipe them (and theirs would never come back).
    assert not any("flush" in statement for statement in statements)
    assert "table inet thermoctl_access" in ruleset

    input_rules = _rules(_chain(ruleset, "input"))
    assert "type filter hook input priority filter; policy drop;" in input_rules
    accepts = [rule for rule in input_rules if rule.endswith("accept")]
    allowed_without_gadget = {
        'iifname "lo" accept',
        "ct state established,related accept",
    }
    for rule in accepts:
        if rule in allowed_without_gadget:
            continue
        if rule.startswith(f'iifname "{GADGET_IFACE}" '):
            continue
        if rule.startswith('iifname "wl*" '):
            continue  # Matter/mDNS, pinned by the test below and tests/test_firewall_e2e.py
        if rule.startswith('iifname "eth0" '):
            continue  # the dongle link, pinned by test_ethernet_exception_* below
        # Neighbour discovery and DHCP replies keep the gateway's own
        # *outgoing* connectivity working on Ethernet/Wi-Fi; they open no
        # service. Anything else must be bound to the gadget.
        assert rule.startswith(
            ("icmpv6 type {", "udp sport 67 udp dport 68", "udp sport 547 udp dport 546")
        ), rule
        assert "tcp" not in rule, rule
    # SSH only on the gadget, and never on Ethernet or link-local.
    assert f'iifname "{GADGET_IFACE}" udp sport 68 udp dport 67 accept' in accepts
    # No other interface may talk to a DHCP server on the gateway.
    assert [rule for rule in accepts if re.search(r"dport 67\b", rule)] == [
        f'iifname "{GADGET_IFACE}" udp sport 68 udp dport 67 accept'
    ]
    ssh_rules = [rule for rule in accepts if "dport 22" in rule]
    assert ssh_rules == [f'iifname "{GADGET_IFACE}" tcp dport 22 accept']
    # `en*` (and any other wired name) stays closed; `eth0` only has the
    # dongle-link exception, pinned by test_ethernet_exception_* below.
    assert not any(re.search(r'"(en|ww|ppp)', rule) for rule in accepts)
    # Link-local only where the owner allowed it: Wi-Fi MLD queries (card 79C4B820).
    assert not any("fe80" in rule for rule in accepts if not rule.startswith('iifname "wl*" '))


def _named_set(ruleset: str, name: str) -> list[str]:
    match = re.search(r"set " + name + r" \{.*?elements = \{(.*?)\}", ruleset, flags=re.S)
    assert match, f"set {name} missing"
    return [element.strip() for element in match.group(1).split(",") if element.strip()]


# The local network of the tenant as the owner decided it: IPv4 private and
# link-local, IPv6 link-local and ULA. A set may be narrower, never wider.
# (`ipaddress.is_private` is no substitute: it calls 2001::/32, Teredo and
# reachable from the internet, "private".)
LOCAL_NETWORKS = [
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
                "fe80::/10", "fc00::/7")
]


def _within_local(net: str) -> bool:
    network = ipaddress.ip_network(net)
    return any(
        network.version == local.version and network.subnet_of(local)  # type: ignore[arg-type]
        for local in LOCAL_NETWORKS
    )


def test_local_network_check_rejects_internet_prefixes() -> None:
    assert _within_local("192.168.178.0/24") and _within_local("fd12:3456::/48")
    for internet in ("2001::/32", "2000::/3", "0.0.0.0/0", "100.64.0.0/10", "::/0",
                     "198.51.100.0/24", "10.0.0.0/7"):
        assert not _within_local(internet), internet


def test_wifi_exception_is_only_matter_and_mdns_from_the_local_network(installed: Path) -> None:
    # Owner decision 2026-12-04 (question 7DECB3D1, card 79C4B820): Matter and
    # mDNS only, only on Wi-Fi, only from the local network. The packets
    # themselves are proven in tests/test_firewall_e2e.py; this pins what a
    # later edit must not widen without anyone noticing.
    ruleset = (installed / RULESET).read_text()
    input_rules = _rules(_chain(ruleset, "input"))
    wifi = [rule for rule in input_rules if '"wl*"' in rule]
    assert wifi, "no Matter/mDNS exception on Wi-Fi"
    services = []
    for rule in wifi:
        # No jump/goto into a chain this test would not see.
        assert rule.startswith('iifname "wl*" ') and rule.endswith(" accept"), rule
        assert "tcp" not in rule, rule
        if "udp dport" not in rule:
            # Multicast membership only: the router's IGMP/MLD queries, so a
            # Wi-Fi access point with multicast snooping keeps sending mDNS
            # to the gateway. Kernel-handled, no service behind it.
            assert rule in {
                'iifname "wl*" ip saddr @tenant_local4 igmp type membership-query accept',
                'iifname "wl*" ip6 saddr fe80::/10 icmpv6 type mld-listener-query accept',
            }, rule
            continue
        services.append(rule)
        # UDP only, and only the two ports.
        ports = re.search(r"udp dport (\{[^}]*\}|\d+) accept$", rule)
        assert ports, rule
        assert set(re.findall(r"\d+", ports.group(1))) <= {"5353", "5540"}, rule
        # Every service rule is bound to a local source set.
        assert ("ip saddr @tenant_local4" in rule) != ("ip6 saddr @tenant_local6" in rule), rule
        # Port 5540 only to the gateway's own unicast address, never to a
        # multicast group or broadcast.
        if "5540" in rule:
            assert "fib daddr . iif type local" in rule, rule
            assert "pkttype" not in rule, rule
        else:
            assert "ip daddr 224.0.0.251" in rule or "ip6 daddr ff02::fb" in rule, rule
    assert services
    # Without answering the router's queries, a snooping access point drops
    # the gateway from 224.0.0.251/ff02::fb after a few minutes (cross review).
    assert {
        'iifname "wl*" ip saddr @tenant_local4 igmp type membership-query accept',
        'iifname "wl*" ip6 saddr fe80::/10 icmpv6 type mld-listener-query accept',
    } <= set(wifi)
    # No other interface gets the exception.
    assert not any(re.search(r"dport[^;]*\b(5353|5540)\b", rule) for rule in input_rules
                   if not rule.startswith('iifname "wl*" '))

    local4 = _named_set(ruleset, "tenant_local4")
    local6 = _named_set(ruleset, "tenant_local6")
    assert local4 and local6
    for net in local4 + local6:
        assert _within_local(net), net
    assert all(ipaddress.ip_network(net).version == 4 for net in local4)
    assert all(ipaddress.ip_network(net).version == 6 for net in local6)
    assert "fe80::/10" in local6 and "fc00::/7" in local6


DONGLE_LINK_SOURCES = [ipaddress.ip_network("172.16.0.2/32"), ipaddress.ip_network("172.20.0.0/28")]
DONGLE_LINK_PORTS = {"8883", "8443"}


def test_ethernet_exception_is_only_the_dongle_link_to_the_two_panel_ports(
    installed: Path,
) -> None:
    # Owner choice 2026-12-05 (specification 19.3, card 5EEFBAB1): the Ethernet
    # socket carries the dongle link and nothing else. It is the one door the
    # decision of 2026-12-01 ("Ethernet accepts nothing") gives up, so this
    # pins everything a later edit must not widen: one rule, TCP only, the two
    # ports, destination the gateway's address on the link, sources only the
    # dongle and the panel network behind it, no IPv6, no other interface.
    ruleset = (installed / RULESET).read_text()
    input_rules = _rules(_chain(ruleset, "input"))
    eth = [rule for rule in input_rules if re.search(r'"eth', rule)]
    assert len(eth) == 1, eth
    rule = eth[0]
    match = re.fullmatch(
        r'iifname "eth0" ip saddr @dongle_link_sources ip daddr 172\.16\.0\.1 '
        r"tcp dport \{ ?(\d+), (\d+) ?\} accept",
        rule,
    )
    assert match, rule
    assert set(match.groups()) == DONGLE_LINK_PORTS
    sources = [ipaddress.ip_network(net) for net in _named_set(ruleset, "dongle_link_sources")]
    assert sources
    for net in sources:
        assert any(net.subnet_of(allowed) for allowed in DONGLE_LINK_SOURCES), net  # type: ignore[arg-type]
    # Only `eth0`, no wildcard (a second adapter is not the dongle), no IPv6.
    assert not any("eth" in rule and "ip6" in rule for rule in input_rules)
    assert not any(re.search(r'"en\*?"', rule) for rule in input_rules)


def test_firewall_blocks_new_inbound_forwarding_from_every_uplink(installed: Path) -> None:
    ruleset = (installed / RULESET).read_text()
    forward_rules = _rules(_chain(ruleset, "forward"))
    # Policy accept keeps container egress (Docker's own forward rules)
    # working; a published container port is unreachable from Ethernet,
    # Wi-Fi or LTE (cross review PR #5).
    assert "type filter hook forward priority filter; policy accept;" in forward_rules
    for prefix in ("eth*", "en*", "wl*", "ww*", "ppp*"):
        assert f'iifname "{prefix}" ct state new drop' in forward_rules, prefix


def test_firewall_unit_manages_only_its_own_table(installed: Path) -> None:
    # Debian's nftables.service flushes the WHOLE ruleset on stop/restart
    # (also on a package upgrade): Docker's tables would be gone and the
    # input filter open for a moment, or for good if the reload fails
    # (cross review PR #5). It is masked; this unit loads the table and
    # never unloads it.
    unit_dir = installed / "etc" / "systemd" / "system"
    unit = (unit_dir / "thermoctl-firewall.service").read_text()
    lines = dict(line.split("=", 1) for line in unit.splitlines() if "=" in line)
    assert lines["ExecStart"] == "/usr/sbin/nft -f /etc/thermoctl/nftables.conf"
    assert "ExecStop" not in lines
    assert "ExecReload" not in lines
    assert "flush" not in unit
    assert lines["DefaultDependencies"] == "no"
    assert "network-pre.target" in lines["Before"].split()
    assert lines["Wants"] == "network-pre.target"
    assert lines["RemainAfterExit"] == "yes"
    for masked in ("nftables.service", "ssh.socket"):
        assert os.readlink(unit_dir / masked) == "/dev/null", masked
    assert not (unit_dir / "sysinit.target.wants" / "nftables.service").exists()


def test_firewall_and_gadget_units_are_enabled(installed: Path) -> None:
    wants = installed / "etc" / "systemd" / "system"
    lib, etc = "/lib/systemd/system", "/etc/systemd/system"
    gadget = "thermoctl-usb-gadget.service"
    expected = {
        "sysinit.target.wants/thermoctl-firewall.service": f"{etc}/thermoctl-firewall.service",
        f"multi-user.target.wants/{gadget}": f"{etc}/{gadget}",
        "multi-user.target.wants/ssh.service": f"{lib}/ssh.service",
        "getty.target.wants/serial-getty@ttyGS0.service": f"{lib}/serial-getty@.service",
    }
    for link, target in expected.items():
        path = wants / link
        assert path.is_symlink(), f"{link} not enabled"
        assert os.readlink(path) == target


# ---------------------------------------------------------------------------
# sshd: gadget address only, certificate only
# ---------------------------------------------------------------------------


def _effective_sshd_config(drop_in: Path, tmp_path: Path) -> dict[str, list[str]]:
    sshd = shutil.which("sshd") or "/usr/sbin/sshd"
    keygen = shutil.which("ssh-keygen")
    if not Path(sshd).exists() or keygen is None:
        pytest.skip("sshd/ssh-keygen not installed on this host")
    host_key = tmp_path / "host_ed25519"
    subprocess.run(  # noqa: S603 -- fixed argument list
        [keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True
    )
    config = tmp_path / "sshd_config"
    config.write_text(drop_in.read_text() + f"\nHostKey {host_key}\n")
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [sshd, "-T", "-f", str(config), "-C", "user=techniker,host=laptop,addr=172.30.7.2"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    effective: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        # Linux sshd prints keys in lower case, macOS's in CamelCase.
        effective.setdefault(key.lower(), []).append(value)
    return effective


def test_sshd_listens_only_on_the_gadget_and_takes_only_certificates(
    installed: Path, tmp_path: Path
) -> None:
    drop_in = installed / "etc" / "ssh" / "sshd_config.d" / "10-thermoctl-technician.conf"
    effective = _effective_sshd_config(drop_in, tmp_path)
    assert effective["listenaddress"] == [f"{GADGET_ADDRESS}:22"]
    assert effective["passwordauthentication"] == ["no"]
    assert effective["kbdinteractiveauthentication"] == ["no"]
    assert effective["permitrootlogin"] == ["no"]
    assert effective["pubkeyauthentication"] == ["yes"]
    # `sshd -T` omits AuthorizedKeysFile when it is "none"; the default
    # (".ssh/authorized_keys .ssh/authorized_keys2") would be printed.
    assert effective.get("authorizedkeysfile", ["none"]) == ["none"]
    assert effective["trustedusercakeys"] == ["/etc/ssh/thermoctl-technician-ca.pub"]
    assert effective["authorizedprincipalsfile"] == ["/etc/ssh/thermoctl-principals/%u"]
    assert effective["allowusers"] == ["techniker"]


def test_sshd_shows_no_raspberry_pi_first_user_banner(installed: Path, tmp_path: Path) -> None:
    # pi-gen's export writes sshd_config.d/rename_user.conf ("SSH may not work until a valid
    # user has been set up") after our stage; sshd takes the first value, and ours sorts first.
    drop_in = installed / "etc" / "ssh" / "sshd_config.d" / "10-thermoctl-technician.conf"
    assert drop_in.name < "rename_user.conf"
    lines = [line.split() for line in drop_in.read_text().splitlines()]
    assert ["Banner", "none"] in lines


def test_ssh_starts_only_after_the_gadget_is_up(installed: Path) -> None:
    drop_in = (
        installed / "etc" / "systemd" / "system" / "ssh.service.d" / "10-thermoctl-usb-gadget.conf"
    ).read_text()
    assert "Requires=thermoctl-usb-gadget.service" in drop_in
    assert "After=thermoctl-usb-gadget.service" in drop_in


def test_no_ca_private_key_and_no_ca_public_key_shipped(installed: Path) -> None:
    # Fail closed: without a CA public key deposited at preparation time no
    # certificate is accepted at all. A private key never belongs on a device.
    assert not (installed / "etc" / "ssh" / "thermoctl-technician-ca.pub").exists()
    for path in installed.rglob("*"):
        if path.is_file() and not path.is_symlink():
            assert b"PRIVATE KEY" not in path.read_bytes(), path


def test_technician_account_and_principal(installed: Path) -> None:
    sysusers = (installed / "etc" / "sysusers.d" / "thermoctl-technician.conf").read_text()
    assert re.search(r"^u techniker - ", sysusers, flags=re.M)
    principals = installed / "etc" / "ssh" / "thermoctl-principals" / "techniker"
    assert principals.read_text().split() == ["techniker"]
    assert stat.S_IMODE(principals.stat().st_mode) == 0o644


def test_networkmanager_leaves_the_gadget_alone(installed: Path) -> None:
    conf = (
        installed / "etc" / "NetworkManager" / "conf.d" / "90-thermoctl-usb-gadget.conf"
    ).read_text()
    assert f"unmanaged-devices=interface-name:{GADGET_IFACE}" in conf


# ---------------------------------------------------------------------------
# Pi boot configuration
# ---------------------------------------------------------------------------


def test_pi_boot_config_enables_gadget_and_uart_once(tmp_path: Path) -> None:
    config, cmdline = _pi_boot_files(tmp_path)
    for _ in range(2):
        result = _install(tmp_path)
        assert result.returncode == 0, result.stderr
    config_lines = config.read_text().splitlines()
    assert config_lines.count("dtoverlay=dwc2,dr_mode=peripheral") == 1
    assert config_lines.count("enable_uart=1") == 1
    cmdline_text = cmdline.read_text()
    assert cmdline_text.count("\n") == 1, "cmdline.txt must stay one line"
    assert cmdline_text.split().count("console=serial0,115200") == 1


def test_amd64_gets_a_serial_login_on_ttys0(tmp_path: Path) -> None:
    # An x86 box has no USB device controller, so no gadget and no SSH; the
    # serial port is its only technician access (cross review PR #5).
    result = _install(tmp_path, arch="amd64")
    assert result.returncode == 0, result.stderr
    link = tmp_path / "etc/systemd/system/getty.target.wants/serial-getty@ttyS0.service"
    assert os.readlink(link) == "/lib/systemd/system/serial-getty@.service"


def test_arm64_does_not_add_a_ttys0_login(installed: Path) -> None:
    link = installed / "etc/systemd/system/getty.target.wants/serial-getty@ttyS0.service"
    assert not link.is_symlink()


SERIAL_DROP_IN = Path(
    "etc/systemd/system/serial-getty@ttyS0.service.d/10-thermoctl-optional-port.conf"
)


def _unit_lines(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_amd64_ttys0_login_is_skipped_quietly_without_a_real_port(tmp_path: Path) -> None:
    # N1 (re-review PR #5): many x86 boxes have a /dev/ttyS0 node but no UART
    # behind it. A getty that waits 90 s for dev-ttyS0.device and then fails
    # leaves the whole system "degraded". The drop-in drops the hard device
    # binding and skips the unit (not fails it) unless the kernel found a UART.
    result = _install(tmp_path, arch="amd64")
    assert result.returncode == 0, result.stderr
    lines = _unit_lines(tmp_path / SERIAL_DROP_IN)
    assert lines[0] == "[Unit]"
    assert "BindsTo=" in lines, "an empty BindsTo= resets the hard device dependency"
    assert not any(line.startswith(("Requires=", "BindsTo=dev-")) for line in lines)
    conditions = [line for line in lines if line.startswith("ExecCondition=")]
    assert len(conditions) == 1
    # sysfs `type` is 0 (PORT_UNKNOWN) for an 8250 port without a UART.
    assert "/sys/class/tty/ttyS0/type" in conditions[0]


def test_amd64_ttys0_condition_tells_a_real_port_from_a_missing_one(tmp_path: Path) -> None:
    result = _install(tmp_path, arch="amd64")
    assert result.returncode == 0, result.stderr
    (condition,) = [
        line for line in _unit_lines(tmp_path / SERIAL_DROP_IN) if line.startswith("ExecCondition=")
    ]
    command = condition.removeprefix("ExecCondition=")
    sysfs = tmp_path / "sysfs" / "ttyS0"
    sysfs.mkdir(parents=True)

    def run(port_type: str | None) -> int:
        (sysfs / "type").unlink(missing_ok=True)
        if port_type is not None:
            (sysfs / "type").write_text(port_type + "\n")
        local = command.replace("/sys/class/tty/ttyS0", str(sysfs))
        return subprocess.run(  # noqa: S602 -- command comes from the shipped drop-in
            local, shell=True, check=False
        ).returncode

    assert run("0") != 0, "port type 0 = no UART: skip"
    assert run(None) != 0, "no sysfs entry: skip"
    assert run("4") == 0, "a probed 16550A: start the login"
    # ExecCondition= skips the unit only for exit codes 1..254 (255 fails it).
    assert run("0") < 255 and run(None) < 255


def test_arm64_gets_no_ttys0_drop_in(installed: Path) -> None:
    assert not (installed / SERIAL_DROP_IN).exists()


def test_ssh_generator_is_masked_so_sshd_has_no_second_door(installed: Path) -> None:
    # N2 (re-review PR #5): Debian 13's systemd-ssh-generator would hand sshd
    # to AF_UNIX/AF_VSOCK sockets, past ListenAddress and the firewall.
    generator = installed / "etc" / "systemd" / "system-generators" / "systemd-ssh-generator"
    assert generator.is_symlink()
    assert os.readlink(generator) == "/dev/null"


def test_first_boot_user_wizard_is_masked(installed: Path) -> None:
    # pi-gen's export enables userconfig.service after our stage: on an image without a preset
    # user it waits on tty8 forever, and whoever attaches a screen and keyboard can rename the
    # first user (member of sudo) and log in. A mask also wins over the later `enable`.
    unit = installed / "etc" / "systemd" / "system" / "userconfig.service"
    assert unit.is_symlink()
    assert os.readlink(unit) == "/dev/null"


def test_development_vm_keeps_the_ssh_generator(tmp_path: Path) -> None:
    result = _install(tmp_path, "--no-access-lockdown")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "etc" / "systemd" / "system-generators").exists()
    assert not (tmp_path / SERIAL_DROP_IN).exists()


# ---------------------------------------------------------------------------
# Development VMs keep their own SSH
# ---------------------------------------------------------------------------


def test_development_vm_opt_out_installs_no_lockdown(tmp_path: Path) -> None:
    result = _install(tmp_path, "--no-access-lockdown")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / RULESET).exists()
    assert not (tmp_path / "etc" / "systemd" / "system" / "thermoctl-firewall.service").exists()
    assert not (
        tmp_path / "etc" / "ssh" / "sshd_config.d" / "10-thermoctl-technician.conf"
    ).exists()
    assert not (tmp_path / "etc" / "systemd" / "system" / "ssh.service.d").exists()


def test_lima_test_vm_uses_the_opt_out() -> None:
    lines = [line for line in LIMA_YAML.read_text().splitlines() if "install.sh --root /" in line]
    assert lines
    assert all("--no-access-lockdown" in line for line in lines)


# ---------------------------------------------------------------------------
# The gadget script itself, against a fake configfs
# ---------------------------------------------------------------------------


def _fake_system(tmp_path: Path, *, with_udc: bool) -> tuple[Path, Path, Path, dict[str, str]]:
    configfs = tmp_path / "configfs"
    (configfs / "usb_gadget").mkdir(parents=True)
    udc_dir = tmp_path / "udc"
    udc_dir.mkdir()
    if with_udc:
        (udc_dir / "1000480000.usb").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    for tool in ("ip", "modprobe"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n')
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "THERMOCTL_GADGET_CONFIGFS": str(configfs),
        "THERMOCTL_GADGET_UDC_DIR": str(udc_dir),
    }
    return configfs, udc_dir, log, env


def test_gadget_script_builds_network_and_console_and_sets_the_address(tmp_path: Path) -> None:
    configfs, _, log, env = _fake_system(tmp_path, with_udc=True)
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(GADGET_SH)], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    gadget = configfs / "usb_gadget" / "thermoctl"
    assert (gadget / "functions" / f"ncm.{GADGET_IFACE}").is_dir()
    assert (gadget / "functions" / f"acm.{GADGET_IFACE}").is_dir()
    assert (gadget / "configs" / "c.1" / f"ncm.{GADGET_IFACE}").is_symlink()
    assert (gadget / "configs" / "c.1" / f"acm.{GADGET_IFACE}").is_symlink()
    assert (gadget / "UDC").read_text().strip() == "1000480000.usb"
    calls = log.read_text().splitlines()
    assert "modprobe libcomposite" in calls
    assert f"ip addr replace {GADGET_ADDRESS}/28 dev {GADGET_IFACE}" in calls
    assert f"ip link set {GADGET_IFACE} up" in calls


def test_gadget_script_fails_without_a_device_controller(tmp_path: Path) -> None:
    # No UDC (x86 mini PC, or a board without OTG): fail, so ssh.service
    # (Requires=) never starts -- the serial console is what remains.
    _, _, log, env = _fake_system(tmp_path, with_udc=False)
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(GADGET_SH)], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert "Kein USB-Device-Controller" in result.stderr
    assert not log.exists() or "ip addr" not in log.read_text()


def test_gadget_script_is_idempotent(tmp_path: Path) -> None:
    _, _, _, env = _fake_system(tmp_path, with_udc=True)
    for _ in range(2):
        result = subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(GADGET_SH)], env=env, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr


def test_gadget_script_names_the_network_interface_in_configfs(tmp_path: Path) -> None:
    # N3 (re-review PR #5): the kernel's `usb%d` is first come, first served --
    # a USB network adapter in host mode could take `usb0` before the gadget
    # and the firewall rule and the address would then sit on the wrong device.
    configfs, _, _, env = _fake_system(tmp_path, with_udc=True)
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(GADGET_SH)], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    gadget = configfs / "usb_gadget" / "thermoctl"
    written = (gadget / "functions" / f"ncm.{GADGET_IFACE}" / "ifname").read_text().strip()
    # The kernel (u_ether.c, gether_set_ifname) takes a template with exactly one "%d" and
    # rejects a plain name with EINVAL: the gadget never came up on the first real CM5.
    assert written.count("%") == 1 and "%d" in written, written
    # The only interface of that template on the device gets the number 0.
    assert written % 0 == GADGET_IFACE


def test_gadget_ifname_is_set_before_the_gadget_is_bound() -> None:
    # configfs makes `ifname` read-only once the function is bound to a UDC.
    script = GADGET_SH.read_text().splitlines()
    ifname_line = next(i for i, line in enumerate(script) if "/ifname" in line)
    bind_line = next(i for i, line in enumerate(script) if '>"$GADGET/UDC"' in line)
    assert ifname_line < bind_line


def test_interface_name_is_the_same_everywhere_and_not_kernel_default() -> None:
    technician = REPO_ROOT / "image" / "common" / "technician"
    script = GADGET_SH.read_text()
    match = re.search(r'^IFACE="([^"]+)"$', script, flags=re.M)
    assert match
    iface = match.group(1)
    assert iface == GADGET_IFACE
    assert not re.fullmatch(r"usb\d+", iface), "kernel default pattern: a host-mode adapter gets it"
    assert len(iface) <= 15, "IFNAMSIZ"
    assert f'iifname "{iface}"' in (technician / "nftables.conf").read_text()
    assert f"interface-name:{iface}" in (technician / "networkmanager-usb-gadget.conf").read_text()
    # No file that acts on the interface may still name the kernel default.
    for name in (
        "nftables.conf",
        "networkmanager-usb-gadget.conf",
        "thermoctl-usb-gadget.sh",
        "sshd-technician.conf",
    ):
        for line in (technician / name).read_text().splitlines():
            if not line.lstrip().startswith("#"):
                assert not re.search(r"\busb\d\b", line), (name, line)
