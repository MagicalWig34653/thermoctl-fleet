"""Tests for `image/common/install.sh` (section 19.3/19.4) -- the shared
recipe applier used by `image/pi/`, `image/x86/`, and
`tools/mac-test-vm/`.

Runs the real script (not a mock of it) against a throwaway directory via
`--root`, always with `--skip-apt` (so these tests never touch the host's
real package manager or need root) -- `--skip-watchdog-build` is used only
where the test does not care about the binaries themselves, to keep the
suite fast; one test below does exercise the real `go build` cross-compile
to prove that part of the script actually works end to end.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "image" / "common" / "install.sh"
BASH = shutil.which("bash") or "/bin/bash"
DIGEST = "sha256:" + "a" * 64
DRY_RUN = ("--arch", "amd64", "--skip-apt", "--skip-watchdog-build", "--agent-digest", DIGEST)


def _run_install_sh(root: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list, no untrusted input
        [BASH, str(INSTALL_SH), "--root", str(root), *extra_args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_requires_arch_unless_skip_watchdog_build(tmp_path: Path) -> None:
    result = _run_install_sh(tmp_path, "--skip-apt")
    assert result.returncode == 2
    assert "--arch is required" in result.stderr


def test_rejects_unknown_arch(tmp_path: Path) -> None:
    result = _run_install_sh(tmp_path, "--arch", "sparc", "--skip-apt", "--skip-watchdog-build")
    assert result.returncode == 2
    assert "must be 'arm64' or 'amd64'" in result.stderr


def test_rejects_unknown_option(tmp_path: Path) -> None:
    result = _run_install_sh(tmp_path, "--bogus")
    assert result.returncode == 2


def test_dry_run_places_expected_files(tmp_path: Path) -> None:
    """`--skip-apt --skip-watchdog-build` still exercises every file-copy
    step -- only `apt-get` and `go build` are skipped."""

    result = _run_install_sh(tmp_path, *DRY_RUN)
    assert result.returncode == 0, result.stderr

    expect_files = [
        "etc/sysusers.d/thermoctl-watchdog.conf",
        "etc/systemd/system/thermoctl-watchdog.service",
        "etc/systemd/system/thermoctl-restore-mover.service",
        "etc/systemd/system/thermoctl-restore-mover.path",
        "etc/systemd/system/thermoctl-firstboot-wifi.service",
        "usr/local/bin/thermoctl-firstboot-wifi",
        "etc/systemd/system/thermoctl-leds.service",
        "etc/udev/rules.d/99-zigbee-stick.rules",
        "etc/apt/apt.conf.d/50unattended-upgrades",
        "etc/apt/apt.conf.d/20auto-upgrades",
        "etc/tmpfiles.d/thermoctl-agent.conf",
        "etc/tmpfiles.d/thermoctl-restore-mover.conf",
        "etc/thermoctl-agent/compose.yml",
        "etc/systemd/system/thermoctl.service",
        "etc/systemd/system/thermoctl-agent-token.service",
        "etc/systemd/system/thermoctl-agent-token.timer",
        "usr/local/bin/thermoctl-start",
        "usr/local/bin/thermoctl-agent-token",
        "boot/firmware/agent-registration.json",
        "var/lib/thermoctl-watchdog/state.env",
    ]
    for relative in expect_files:
        assert (tmp_path / relative).is_file(), f"missing {relative}"

    expect_dirs = [
        "boot/firmware/thermoctl",
        "var/lib/thermoctl-agent",
        "var/lib/thermoctl-restore-mover",
        "var/lib/thermoctl",
        "run/thermoctl-agent",
    ]
    for relative in expect_dirs:
        assert (tmp_path / relative).is_dir(), f"missing directory {relative}"


def test_dry_run_is_idempotent(tmp_path: Path) -> None:
    """Running the script twice against the same root must not fail the
    second time, and must not re-create the pre-set state file once it
    already exists (section 22.5: the agent is meant to overwrite it with
    a real proven revision, this script must never clobber that back to
    the placeholder)."""

    first = _run_install_sh(tmp_path, *DRY_RUN)
    assert first.returncode == 0, first.stderr

    state_file = tmp_path / "var/lib/thermoctl-watchdog/state.env"
    state_file.write_text(f"desired={DIGEST}\nproven={DIGEST}\nsince=1\n", encoding="utf-8")

    second = _run_install_sh(tmp_path, *DRY_RUN)
    assert second.returncode == 0, second.stderr
    assert "since=1" in state_file.read_text(encoding="utf-8")


def test_does_not_touch_registration_file_if_already_present(tmp_path: Path) -> None:
    """A real registration file written by `tools/flash_image.py` must
    survive a later re-provision (e.g. the test VM's own re-apply) --
    install.sh must never overwrite it back to the empty template."""

    _run_install_sh(tmp_path, "--arch", "arm64", "--skip-apt", "--skip-watchdog-build")
    registration_file = tmp_path / "boot/firmware/agent-registration.json"
    registration_file.write_text('{"fleet_address": "https://example.invalid"}', encoding="utf-8")

    _run_install_sh(tmp_path, "--arch", "arm64", "--skip-apt", "--skip-watchdog-build")
    assert "example.invalid" in registration_file.read_text(encoding="utf-8")


def test_never_invokes_apt_get_with_skip_apt(tmp_path: Path) -> None:
    """Belt and braces on top of the exit-code assertions above: replaces
    `apt-get` on PATH with a script that fails loudly if ever invoked, and
    confirms a full `--skip-apt` run still succeeds."""

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_apt_get = fake_bin / "apt-get"
    fake_apt_get.write_text("#!/bin/sh\necho apt-get must not run under --skip-apt >&2\nexit 1\n")
    fake_apt_get.chmod(0o755)

    root = tmp_path / "root"
    root.mkdir()
    env = {"PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(tmp_path)}
    result = subprocess.run(  # noqa: S603 -- fixed argument list, no untrusted input
        [
            BASH,
            str(INSTALL_SH),
            "--root",
            str(root),
            "--arch",
            "arm64",
            "--skip-apt",
            "--skip-watchdog-build",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain not installed")
def test_builds_real_static_watchdog_binaries(tmp_path: Path) -> None:
    """Exercises the one step the other tests above deliberately skip:
    cross-compiling the three real watchdog binaries with
    `GOOS=linux GOARCH=<target> CGO_ENABLED=0 go build`, same as a real
    image build would. Confirms they exist, are non-empty, and -- via
    `file`, best-effort -- look like static linux binaries for the
    requested architecture rather than whatever `go build` would have
    produced for the host by default."""

    result = _run_install_sh(tmp_path, "--arch", "arm64", "--skip-apt")
    assert result.returncode == 0, result.stderr

    bin_dir = tmp_path / "usr/local/bin"
    for name in ("thermoctl-watchdog", "thermoctl-leds", "thermoctl-restore-mover"):
        binary = bin_dir / name
        assert binary.is_file()
        assert binary.stat().st_size > 0
        assert binary.stat().st_mode & 0o111  # executable bit set

    file_binary = shutil.which("file")
    if file_binary is not None:
        output = subprocess.run(  # noqa: S603 -- fixed argument list, no untrusted input
            [file_binary, str(bin_dir / "thermoctl-watchdog")],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "ARM aarch64" in output or "arm64" in output.lower()


def test_rejects_malformed_agent_digest(tmp_path: Path) -> None:
    result = _run_install_sh(
        tmp_path,
        "--arch",
        "amd64",
        "--skip-apt",
        "--skip-watchdog-build",
        "--agent-digest",
        "latest",
    )
    assert result.returncode == 2
    assert "--agent-digest" in result.stderr


def test_without_digest_writes_no_state_file(tmp_path: Path) -> None:
    """An empty `desired` is rejected by watchdog/state.go, so no file at
    all (with a warning) beats a file the watchdog cannot parse."""

    result = _run_install_sh(tmp_path, "--arch", "amd64", "--skip-apt", "--skip-watchdog-build")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "var/lib/thermoctl-watchdog/state.env").exists()
    assert "NOT writing the watchdog state file" in result.stderr


def test_every_unit_runs_as_a_user_the_recipe_creates(tmp_path: Path) -> None:
    """F40: a missing user fails the unit with 217/USER, for ever."""

    result = _run_install_sh(tmp_path, *DRY_RUN)
    assert result.returncode == 0, result.stderr
    created: dict[str, list[str]] = {}
    for conf in (tmp_path / "etc/sysusers.d").glob("*.conf"):
        for line in conf.read_text(encoding="utf-8").splitlines():
            if line.startswith("u "):
                created[line.split()[1]] = line.split()
    wanted = {
        line.split("=", 1)[1].strip()
        for unit in (tmp_path / "etc/systemd/system").glob("*.service")
        if unit.is_file()
        for line in unit.read_text(encoding="utf-8").splitlines()
        if line.startswith("User=")
    }
    assert {"thermoctl-watchdog", "thermoctl-leds"} <= wanted
    assert wanted - {"root"} <= created.keys()
    for service in ("thermoctl-watchdog", "thermoctl-leds"):
        assert created[service][-1] == "/usr/sbin/nologin"


def test_the_led_user_may_write_the_two_leds_and_nothing_else(tmp_path: Path) -> None:
    result = _run_install_sh(tmp_path, *DRY_RUN)
    assert result.returncode == 0, result.stderr
    rule = (tmp_path / "etc/udev/rules.d/98-thermoctl-leds.rules").read_text(encoding="utf-8")
    (line,) = [entry for entry in rule.splitlines() if entry and not entry.startswith("#")]
    assert 'SUBSYSTEM=="leds"' in line and 'KERNEL=="thermoctl-*"' in line
    assert "/usr/bin/chgrp thermoctl-leds /sys%p/brightness" in line
    assert "/usr/bin/chmod 0664 /sys%p/brightness" in line


def test_the_technician_has_a_home_directory(tmp_path: Path) -> None:
    """sysusers names a home but never creates it: login then complains and starts in `/`."""

    result = _run_install_sh(tmp_path, *DRY_RUN)
    assert result.returncode == 0, result.stderr
    account = (tmp_path / "etc/sysusers.d/thermoctl-technician.conf").read_text(encoding="utf-8")
    home = next(line for line in account.splitlines() if line.startswith("u ")).split()[-2]
    tmpfiles = (tmp_path / "etc/tmpfiles.d/thermoctl-technician.conf").read_text(encoding="utf-8")
    entries = [e.split() for e in tmpfiles.splitlines() if e and not e.startswith("#")]
    assert ["d", home, "0700", "techniker", "techniker", "-"] in entries


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain not installed")
def test_recipe_state_file_is_accepted_by_the_watchdog(tmp_path: Path) -> None:
    """F41: the recipe's own state file, read by the real watchdog binary
    in -check-mode (the same parser the running watchdog uses)."""

    root = tmp_path / "root"
    result = _run_install_sh(root, *DRY_RUN)
    assert result.returncode == 0, result.stderr

    binary = tmp_path / "thermoctl-watchdog"
    subprocess.run(  # noqa: S603 -- fixed argument list, no untrusted input
        ["go", "build", "-o", str(binary), "."],  # noqa: S607
        cwd=REPO_ROOT / "watchdog",
        check=True,
        capture_output=True,
    )
    check = subprocess.run(  # noqa: S603 -- fixed argument list, no untrusted input
        [str(binary), "-check-mode", "-file", str(root / "var/lib/thermoctl-watchdog/state.env")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr
    assert f"DESIRED={DIGEST}" in check.stdout
    assert f"PROVEN={DIGEST}" in check.stdout


def test_first_boot_services_are_installed_and_enabled(
    tmp_path: Path,
) -> None:
    result = _run_install_sh(tmp_path, *DRY_RUN)
    assert result.returncode == 0, result.stderr
    for script in ("thermoctl-preload", "thermoctl-register"):
        assert (tmp_path / "usr/local/bin" / script).stat().st_mode & 0o111
        wanted = tmp_path / f"etc/systemd/system/multi-user.target.wants/{script}.service"
        assert wanted.is_symlink(), script
