"""Checks that the image configuration under `image/` is plausible.

**Not a buildability check** in the sense of an actual image build. A full
pi-gen or mkosi/debos run takes 30-60 minutes and, per the task, does not belong
in every commit (see `image/README.md`, "State of this scaffold"). This tool
instead only reads the configuration files and checks them for obvious errors --
an empty or duplicated package list, a missing udev rule, a template for
`agent-registration.json` whose fields no longer match
`protocol.registration.AgentRegistrationFile`. Called by
`.github/workflows/image.yml` on every run and directly by
`tests/test_image_config.py`.

Model: thermoctl's `tools/env_nach_addon.py` and the Home-Assistant-add-on-side
`pruefe-konfiguration.py` (see thermoctl/CLAUDE.md) -- the same role for this
repository: a fast check that runs both locally and in CI, no substitute for an
actual build.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from agent.encryption import DEFAULT_RECIPIENTS_FILE
from agent.registration import DEFAULT_REGISTRATION_FILE
from protocol.registration import AgentRegistrationFile

IMAGE_DIR = Path(__file__).resolve().parent.parent / "image"

# The one boot-partition path every consumer must agree on (section 19,
# image/README.md's "Boot partition path"). Both images mount their boot
# partition here: Raspberry Pi OS's own FAT32 partition for `image/pi/`,
# and the amd64 ESP for `image/x86/` via `mkosi.repart/00-esp.conf` +
# the static fstab line in `mkosi.postinst.chroot` (not mkosi's own
# `/efi` default). `check_boot_partition_path_consistency` below is the
# one place that cross-checks every file that hard-codes this path
# against this single constant, so a future edit that drifts one of them
# (reintroducing a per-target `/efi` path, for example) fails loudly here
# instead of only showing up on a real device.
BOOT_PARTITION_PATH = "/boot/firmware"

# Debian package names: lowercase letters, digits, +, -, . -- see Debian Policy
# §5.6.7. No spaces, no version spec (see packages.txt).
_PACKAGE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9+.-]*$")


class ImageError(Exception):
    """A configuration file under `image/` is not plausible."""


def read_package_list(path: Path) -> list[str]:
    """Reads a package list, without comment and blank lines."""

    lines = path.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def check_package_list(path: Path) -> list[str]:
    """Checks the shared package list (section 19.3) and returns it.

    Raises `ImageError` if the list is empty, a package name does not look like a
    Debian package name, or a name appears more than once.
    """

    packages = read_package_list(path)
    if not packages:
        raise ImageError(f"{path}: contains not a single package.")

    invalid = [p for p in packages if not _PACKAGE_NAME_PATTERN.match(p)]
    if invalid:
        raise ImageError(f"{path}: does not look like a Debian package name: {invalid!r}.")

    duplicates = {p for p in packages if packages.count(p) > 1}
    if duplicates:
        raise ImageError(f"{path}: package(s) listed twice: {sorted(duplicates)!r}.")

    return packages


# The four packages that actually provide "docker compose" (the v2 CLI
# subcommand watchdog/runtime.go invokes) and the container runtime it
# swaps -- from Docker's own apt repository (image/common/apt/), per the
# project owner's 2026-09-27 decision, not from Debian. Checked in one
# place so a future edit of packages.txt can't silently drop one of the
# four without a test failing.
_DOCKER_REPO_PACKAGES = frozenset(
    {"docker-ce", "docker-ce-cli", "containerd.io", "docker-compose-plugin"}
)

# Names that must never reappear in packages.txt: docker.io is Debian's own
# (obsolete for this purpose) Docker package, and docker-compose-v2 never
# existed as a Debian 13 "trixie" package at all (the P5.E finding this
# fix responds to, docs/STATUS.md).
_FORBIDDEN_DOCKER_PACKAGES = frozenset({"docker.io", "docker-compose-v2"})


def check_docker_packages_from_official_repo(packages: list[str]) -> None:
    """Checks that `packages.txt` names the Docker-repo packages (section 19,
    P5.E fix) instead of Debian's own `docker.io`/`docker-compose-v2` --
    the latter either only provides the legacy v1 script or, for
    `docker-compose-v2`, does not exist in Debian 13 "trixie" at all
    (`docs/STATUS.md`, P5.E). Does not by itself check *where* apt would
    install these four packages from -- that is `check_docker_apt_source`
    and `check_docker_apt_preferences` below.
    """

    missing = sorted(_DOCKER_REPO_PACKAGES - set(packages))
    if missing:
        raise ImageError(
            f"packages.txt: missing Docker-repo package(s) {missing!r} "
            f"(image/common/apt/, section 19)."
        )

    present_forbidden = sorted(_FORBIDDEN_DOCKER_PACKAGES & set(packages))
    if present_forbidden:
        raise ImageError(
            f"packages.txt: forbidden package(s) still present {present_forbidden!r} -- "
            f"docker.io is Debian's own package and docker-compose-v2 does not exist "
            f"in Debian 13 'trixie' at all (docs/STATUS.md, P5.E)."
        )


# Docker's published release key fingerprint, pinned here so a change to it
# in image/common/apt/fetch-docker-key.sh cannot silently drift from what
# this check expects -- see that script's own comment for how to verify it
# against Docker's documentation before ever changing this value.
_DOCKER_KEY_FINGERPRINT = "9DC858229FC7DD38854AE2D88D81803C0EBFCD88"


def check_docker_apt_source(path: Path) -> None:
    """Checks the deb822 repository definition for Docker's official apt
    repository (image/common/apt/docker.sources).

    Asserts the file exists, is a deb822 stanza naming Docker's repository,
    and uses `Signed-By:` (a keyring file, not a system-wide `apt-key add`,
    which would trust the key for every repository on the system) rather
    than being unsigned.
    """

    if not path.is_file():
        raise ImageError(f"{path}: Docker apt repository definition is missing.")
    content = path.read_text(encoding="utf-8")
    required = [
        "URIs: https://download.docker.com/linux/debian",
        "Suites: trixie",
        "Signed-By:",
    ]
    missing = [line for line in required if line not in content]
    if missing:
        raise ImageError(f"{path}: missing required field(s): {missing!r}.")


def check_docker_apt_preferences(path: Path) -> None:
    """Checks the apt pinning file that restricts Docker's official apt
    repository to exactly the four packages it is meant to provide
    (`_DOCKER_REPO_PACKAGES`), not arbitrary packages that happen to share
    a name with something published there.

    Cross-review finding: a low-but-*positive* priority for "everything
    else from this origin" (e.g. 1) still lets apt install a package that
    exists ONLY at that origin -- exactly what would happen for docker-ce's
    own Recommends (`docker-ce-rootless-extras`, `docker-buildx-plugin`) if
    they were ever pulled in. Only a **negative** priority
    (`apt_preferences(5)`: "never installed") actually forecloses that, so
    this asserts the wildcard stanza is pinned to exactly `-1`, not merely
    "some low number" -- and that nothing is left at the old, too-permissive
    `1`.
    """

    if not path.is_file():
        raise ImageError(f"{path}: Docker apt preferences file is missing.")
    content = path.read_text(encoding="utf-8")
    if 'origin "download.docker.com"' not in content:
        raise ImageError(f'{path}: does not pin origin "download.docker.com".')

    priorities = [
        line.split(":", 1)[1].strip()
        for line in content.splitlines()
        if line.strip().startswith("Pin-Priority:")
    ]
    if "-1" not in priorities:
        raise ImageError(
            f"{path}: does not pin everything else from this origin to -1 -- a "
            f"low-but-positive priority would still let apt install a "
            f"Docker-repo-only package (e.g. docker-buildx-plugin via Recommends)."
        )
    if "600" not in priorities:
        raise ImageError(f"{path}: does not pin the named Docker-repo packages to 600.")
    if "1" in priorities:
        raise ImageError(
            f"{path}: still pins something at priority 1 -- too permissive, must be -1."
        )

    missing_packages = [pkg for pkg in _DOCKER_REPO_PACKAGES if pkg not in content]
    if missing_packages:
        raise ImageError(
            f"{path}: does not name Docker-repo package(s) {sorted(missing_packages)!r}."
        )


def check_docker_key_fetch(path: Path) -> None:
    """Checks the documented, verified fetch step for Docker's apt signing
    key (image/common/apt/fetch-docker-key.sh) -- the keyring itself is not
    committed to this repository (a stale or silently-replaced binary blob
    is a worse failure mode than a fetch step that fails loudly), so this
    script has to actually verify what it fetches.

    Asserts the pinned fingerprint (`_DOCKER_KEY_FINGERPRINT`) appears in
    the script, and that the script both fetches a key from Docker's
    repository and refuses to proceed on a mismatch -- not just that a
    fingerprint-looking string is quoted somewhere for documentation.

    Cross-review finding: also asserts the script actually rejects a
    download containing more than one primary key. Comparing only the
    *first* fingerprint in the download is not enough -- a file can validly
    contain several concatenated OpenPGP key blocks, and the whole raw file
    still gets installed as the keyring even if only the first key's
    fingerprint was ever checked, letting an unverified second key ride
    along and be trusted by apt for this repository too.
    `tests/test_fetch_docker_key.py` exercises this behaviourally (with a
    real `gpg`, if installed); this only checks the script's own source for
    the "exactly one primary key" enforcement so a regression can't drop it
    silently.
    """

    if not path.is_file():
        raise ImageError(f"{path}: Docker apt key fetch script is missing.")
    content = path.read_text(encoding="utf-8")
    if _DOCKER_KEY_FINGERPRINT not in content:
        raise ImageError(f"{path}: pinned fingerprint {_DOCKER_KEY_FINGERPRINT!r} not found.")
    if "download.docker.com/linux/debian/gpg" not in content:
        raise ImageError(f"{path}: does not fetch Docker's published key.")
    if "exit 1" not in content:
        raise ImageError(f"{path}: does not appear to refuse a fingerprint mismatch.")
    if "PUB_COUNT" not in content or "pub:" not in content:
        raise ImageError(
            f"{path}: does not appear to reject a download containing more than "
            f"one primary key (no primary-key count check found)."
        )


def check_udev_rule(path: Path) -> None:
    """Checks that the Zigbee stick rule contains at least one real rule line."""

    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not any("SUBSYSTEM" in line for line in lines):
        raise ImageError(f"{path}: contains no SUBSYSTEM rule line.")


def check_agent_registration_template(path: Path) -> None:
    """Checks that the empty template carries every required field of
    `AgentRegistrationFile` and nothing the protocol does not know.

    The actual purpose: a drift between `protocol/registration.py` and this
    template shows up here, instead of only at the preparation tool (section
    19.5) that fills the template at runtime.
    """

    content = json.loads(path.read_text(encoding="utf-8"))
    fields = AgentRegistrationFile.model_fields
    known_fields = set(fields)
    required_fields = {name for name, field in fields.items() if field.is_required()}
    actual_fields = set(content)
    # Optional fields (the second fleet address, card B307C101) may be present
    # or absent -- the preparation tool writes them only when it has a value.
    if not required_fields <= actual_fields <= known_fields:
        raise ImageError(
            f"{path}: fields {sorted(actual_fields)!r} do not match "
            f"protocol.registration.AgentRegistrationFile {sorted(known_fields)!r} "
            f"(required: {sorted(required_fields)!r})."
        )


def check_watchdog_unit(path: Path) -> None:
    """Checks that the systemd unit reused by both images exists."""

    if not path.is_file():
        raise ImageError(f"{path}: watchdog unit is missing.")


def check_leds_unit(path: Path) -> None:
    """Checks that the status-LED program's systemd unit exists (P5.7,
    section 23, "Decided afterward") -- same reasoning and same shape as
    `check_watchdog_unit` above, for the separate program's own unit."""

    if not path.is_file():
        raise ImageError(f"{path}: thermoctl-leds unit is missing.")


def check_restore_mover_units(service_path: Path, path_unit_path: Path) -> None:
    """Checks that both of `watchdog/cmd/thermoctl-restore-mover`'s own
    systemd units exist (P5.5c, section 15.3's second "Decided afterward"
    paragraph) -- the oneshot `.service` and the `.path` unit that
    triggers it, same reasoning and same shape as `check_watchdog_unit`/
    `check_leds_unit` above, extended to two files instead of one because
    this program (unlike the watchdog/thermoctl-leds) is triggered by a
    path unit rather than running continuously -- see the `.path` unit's
    own comment for why a path unit was chosen over a periodic timer.

    Also asserts the `.path` unit actually names the `.service` unit as
    its `Unit=` target, and that the watched path matches
    `agent/__main__.py`'s own `--restore-staging-dir` default plus
    `agent.restore.MANIFEST_FILENAME` -- a plausibility check, not a real
    systemd config validation, the same bound this whole module's own
    docstring already states.

    **Cross-review hardening finding:** also asserts the `.service` unit
    sandboxes this program even though it runs as root (unlike the
    watchdog/thermoctl-leds units, both already unprivileged) --
    `NoNewPrivileges=yes`, `ProtectHome=yes`, `PrivateTmp=yes`,
    `ProtectSystem=strict` plus a `ReadWritePaths=` naming exactly the
    four directories this program's own `Config` (main.go) ever touches,
    nothing more. `PrivateNetwork=true` was already required before this
    finding (mirrors the watchdog/thermoctl-leds units) and is checked
    again here alongside the newer directives so a regression removing
    any one of them is caught in one place.

    **P5.5d, narrower ReadWritePaths=:** the original grant named
    `/var/lib/thermoctl-agent` itself (the staging directory's *parent*),
    which also holds the agent's own device token and age identity --
    tracked as an open point after P5.5c's own merge. Now that
    `move.go::removeStagingContents` only ever clears the staging
    directory's *contents* (never the directory entry itself, see that
    function's own docstring), the mover only ever needs write access to
    the staging directory itself
    (`/var/lib/thermoctl-agent/pending-restore`), so this check now
    additionally asserts that the broader, no-longer-needed
    `/var/lib/thermoctl-agent` path is **not** present in
    `ReadWritePaths=` at all -- checked as a whitespace-delimited token,
    not a substring, so the still-required
    `/var/lib/thermoctl-agent/pending-restore` entry itself does not
    trip this check.
    """

    if not service_path.is_file():
        raise ImageError(f"{service_path}: thermoctl-restore-mover service unit is missing.")
    if not path_unit_path.is_file():
        raise ImageError(f"{path_unit_path}: thermoctl-restore-mover path unit is missing.")

    path_unit_content = path_unit_path.read_text(encoding="utf-8")
    if "Unit=thermoctl-restore-mover.service" not in path_unit_content:
        raise ImageError(
            f"{path_unit_path}: does not name thermoctl-restore-mover.service as its Unit= target."
        )
    if "PathExists=/var/lib/thermoctl-agent/pending-restore/manifest.json" not in path_unit_content:
        raise ImageError(
            f"{path_unit_path}: does not watch "
            f"/var/lib/thermoctl-agent/pending-restore/manifest.json (agent/__main__.py's "
            f"own --restore-staging-dir default plus agent.restore.MANIFEST_FILENAME)."
        )

    service_content = service_path.read_text(encoding="utf-8")
    required_hardening = [
        "PrivateNetwork=true",
        "NoNewPrivileges=yes",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "ProtectSystem=strict",
        "ReadWritePaths=",
    ]
    missing_hardening = [line for line in required_hardening if line not in service_content]
    if missing_hardening:
        raise ImageError(
            f"{service_path}: missing sandboxing directive(s) {missing_hardening!r} -- this "
            f"program runs as root, so its systemd unit has to narrow what it can reach "
            f"itself."
        )

    required_paths = [
        "/var/lib/thermoctl-agent/pending-restore",
        "/var/lib/thermoctl",
        "/var/lib/zigbee2mqtt",
        "/var/lib/thermoctl-restore-mover",
    ]
    read_write_line = next(
        (line for line in service_content.splitlines() if line.startswith("ReadWritePaths=")),
        "",
    )
    missing_paths = [path for path in required_paths if path not in read_write_line]
    if missing_paths:
        raise ImageError(
            f"{service_path}: ReadWritePaths= is missing required path(s) {missing_paths!r}."
        )

    # P5.5d: the broader, no-longer-needed grant on the staging
    # directory's *parent* must not reappear -- checked as a
    # whitespace-delimited token of the ReadWritePaths= value (a
    # substring check would also match the still-required
    # ".../pending-restore" entry, which legitimately starts with this
    # same prefix).
    listed_paths = read_write_line.removeprefix("ReadWritePaths=").split()
    if "/var/lib/thermoctl-agent" in listed_paths:
        raise ImageError(
            f"{service_path}: ReadWritePaths= still names /var/lib/thermoctl-agent itself "
            f"(P5.5d) -- that directory also holds the agent's own device token and age "
            f"identity; this program only ever needs "
            f"/var/lib/thermoctl-agent/pending-restore."
        )


def check_agent_compose_file(path: Path) -> None:
    """Checks the fixed compose file the watchdog re-applies on every swap
    (P5.6, cross-review R5) -- not a real YAML parse (no third-party
    dependency needed for a plausibility check), just the handful of plain
    substrings that would silently defeat R1/R5 if lost: never pulling from
    a registry, never fighting the watchdog's own restart-policy semantics,
    and referencing the exact fixed tag `watchdog/runtime.go`'s Start
    always tags to before re-applying this file.

    **P5.7 hot-fix, cross-review finding:** also asserts the two mounts the
    agent's atomically-replaced files (state file, health report, the new
    status-LED file) depend on are **directories**, not individual files --
    a single-file bind mount cannot be replaced by the temp-file-plus-
    rename pattern `agent/loop.py` uses throughout (rename only succeeds
    within the filesystem/directory it started in; see this file's own
    comment and `docs/STATUS.md`'s P5.7 hot-fix entry for the full
    account). Checked both ways: the two directory-mount lines must be
    present, and the old single-file mount lines this bug shipped with
    must **not** be -- a regression back to file-level mounts would
    otherwise pass every other check here unnoticed.

    **P5.7 hot-fix, round 2:** also asserts `group_add` puts the agent
    into the host's Docker group via `${DOCKER_GID:?...}` -- without it,
    the agent (an unprivileged uid, 10002, not root) can have the socket
    bind-mounted into its container and still be refused by the daemon at
    the far end of it, since the socket itself is owned `root:docker
    0660` on the host.

    **P5.5a:** also asserts the three read-only mounts backups need are
    present -- the boot-partition recipients file
    (`agent/encryption.py`'s own documented path,
    `/boot/firmware/thermoctl`), thermoctl's own data directory, and
    Zigbee2MQTT's data directory. All three carry an explicit `:ro` suffix
    in the required line itself, so a future edit that widened one of them
    to read-write would fail this check immediately, the same "structural
    check, not just presence" reasoning the mount-type check above already
    applies to the state-file/health-report directories.
    """

    if not path.is_file():
        raise ImageError(f"{path}: agent compose file is missing.")
    content = path.read_text(encoding="utf-8")
    required = [
        "pull_policy: never",
        "restart: on-failure",
        "image: thermoctl-agent:current",
        "- /var/lib/thermoctl-watchdog:/var/lib/thermoctl-watchdog",
        "- /run/thermoctl-agent:/run/thermoctl-agent",
        "group_add:",
        "${DOCKER_GID:?",
        "- /boot/firmware/thermoctl:/boot/firmware/thermoctl:ro",
        "- /boot/firmware/agent-registration.json:/boot/firmware/agent-registration.json:ro",
        "- /var/lib/thermoctl:/var/lib/thermoctl:ro",
        "- /var/lib/zigbee2mqtt:/var/lib/zigbee2mqtt:ro",
        # P5.5c/P5.5d: the mover's status file (and, since P5.5d, its own
        # journal) directory -- read-only, and a directory mount (not a
        # single-file one) for the same temp-file-plus-rename reasoning as
        # the other two directory mounts above, even though this mount's
        # *writer* is a different, bare-system program, not this
        # container. Persistent (/var/lib), not /run (P5.5d) -- the
        # journal has to survive the mover's own process exiting.
        "- /var/lib/thermoctl-restore-mover:/var/lib/thermoctl-restore-mover:ro",
    ]
    missing = [line for line in required if line not in content]
    if missing:
        raise ImageError(f"{path}: missing required line(s): {missing!r}.")

    forbidden = [
        "/var/lib/thermoctl-watchdog/state.env:/var/lib/thermoctl-watchdog/state.env",
        "/run/thermoctl-agent-health.env:/run/thermoctl-agent-health.env",
    ]
    present = [line for line in forbidden if line in content]
    if present:
        raise ImageError(
            f"{path}: single-file bind mount(s) present, must be directory "
            f"mounts instead (P5.7 hot-fix): {present!r}."
        )
    _check_thermoctl_service(path, content)


def _check_thermoctl_service(path: Path, content: str) -> None:
    """Card 8ACFE50A: thermoctl runs as the second service of the same file, so
    both share the project network and the agent reaches it by name. Preloaded
    image, never pulled; its env file is optional, because the watchdog brings
    up `agent` from this file before `thermoctl.service` has written it."""

    required = [
        "image: thermoctl:current",
        "container_name: thermoctl\n",
        "THERMOCTL_URL: http://thermoctl:8000",
        "- /var/lib/thermoctl:/data",
        "path: thermoctl.env",
    ]
    missing = [line for line in required if line not in content]
    if missing:
        raise ImageError(f"{path}: thermoctl service incomplete, missing {missing!r}.")
    if len(re.findall(r"^    pull_policy: never$", content, re.MULTILINE)) != 2:
        raise ImageError(f"{path}: agent and thermoctl both need pull_policy: never.")
    if not re.search(r"- path: thermoctl\.env\n +required: false\n", content):
        raise ImageError(f"{path}: thermoctl.env must be optional (required: false).")


# The uid/gid docker/Dockerfile.agent's `agent` user/group is pinned to --
# checked in two independent places (this module and the Dockerfile
# itself) precisely so neither can silently drift from the other (P5.7
# hot-fix, cross-review: a root-owned /run/thermoctl-agent gave the
# actually-unprivileged agent container no write permission at all).
_AGENT_UID_GID = "10002"


def check_tmpfiles_entry(path: Path) -> None:
    """Checks that the tmpfiles.d snippet recreating `/run/thermoctl-agent`
    on every boot exists, actually names that directory, and -- the
    cross-review finding this check exists for -- owns it by the agent
    container's own uid/gid (`_AGENT_UID_GID`, matching
    `docker/Dockerfile.agent`'s pinned `agent` user/group), not root.
    Without the directory existing at all, `image/common/agent-compose
    .yml`'s directory mount has nothing to bind to before the agent
    container starts; without the right ownership, the agent can open the
    directory (mode 0755, world-readable) but never write into it.

    Parses the one real `d <path> <mode> <uid> <gid> <age> [argument]`
    line structurally (comments and blank lines skipped) rather than a
    plain substring match: a substring check for "10002" would pass even
    if that number showed up in the wrong field (or in a comment) while
    the actual uid/gid line still said "root".
    """

    if not path.is_file():
        raise ImageError(f"{path}: tmpfiles.d entry for /run/thermoctl-agent is missing.")
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    entries = [line for line in lines if line.split()[1:2] == ["/run/thermoctl-agent"]]
    if not entries:
        raise ImageError(f"{path}: does not define /run/thermoctl-agent.")
    fields = entries[0].split()
    if len(fields) < 5:
        raise ImageError(
            f"{path}: entry for /run/thermoctl-agent has too few fields: {entries[0]!r}."
        )
    _entry_type, _entry_path, _mode, uid, gid = fields[:5]
    if uid != _AGENT_UID_GID or gid != _AGENT_UID_GID:
        raise ImageError(
            f"{path}: /run/thermoctl-agent is owned by {uid}:{gid}, must be "
            f"{_AGENT_UID_GID}:{_AGENT_UID_GID} (docker/Dockerfile.agent's "
            f"pinned agent uid/gid) -- a root-owned directory gives the "
            f"unprivileged agent container no write permission."
        )


def check_restore_mover_tmpfiles_entry(path: Path) -> None:
    """Checks the tmpfiles.d snippet recreating `/var/lib/thermoctl-restore-mover`
    on every boot (P5.5c, moved from `/run/thermoctl-restore-mover` to a
    persistent path by P5.5d -- see that program's own
    `thermoctl-restore-mover.service` comment for why the journal it holds
    since P5.5d must survive a reboot) -- same shape as `check_tmpfiles_entry`
    above, but expecting `root:root` ownership instead of the agent's own
    uid/gid: this directory's only writer is
    `watchdog/cmd/thermoctl-restore-mover` itself, which runs as root (see
    that program's own `.service` unit for why), not the agent container.
    The agent container only ever reads the status file inside it
    (read-only mount, `image/common/agent-compose.yml`), which mode 0755
    already permits regardless of which uid owns the directory."""

    if not path.is_file():
        raise ImageError(
            f"{path}: tmpfiles.d entry for /var/lib/thermoctl-restore-mover is missing."
        )
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    entries = [line for line in lines if line.split()[1:2] == ["/var/lib/thermoctl-restore-mover"]]
    if not entries:
        raise ImageError(f"{path}: does not define /var/lib/thermoctl-restore-mover.")
    fields = entries[0].split()
    if len(fields) < 5:
        raise ImageError(
            f"{path}: entry for /var/lib/thermoctl-restore-mover has too few fields: "
            f"{entries[0]!r}."
        )
    _entry_type, _entry_path, _mode, uid, gid = fields[:5]
    if uid != "root" or gid != "root":
        raise ImageError(
            f"{path}: /var/lib/thermoctl-restore-mover is owned by {uid}:{gid}, must be "
            f"root:root -- its only writer (thermoctl-restore-mover) runs as root, "
            f"not the agent's own uid/gid."
        )


def check_restore_staging_tmpfiles_entry(path: Path) -> None:
    """Checks the tmpfiles.d entry ensuring `/var/lib/thermoctl-agent/pending-restore`
    (agent/__main__.py's own `--restore-staging-dir` default) exists, with
    the agent's own uid/gid, at boot (P5.5d) -- see
    `image/common/tmpfiles.d/thermoctl-agent.conf`'s own comment for why
    this is belt and braces rather than strictly required (the directory
    is also created lazily by `agent.restore._create_and_verify_safe_dir`)
    and why `watchdog/cmd/thermoctl-restore-mover.service`'s own narrowed
    `ReadWritePaths=` (P5.5d, `check_restore_mover_units` above) makes its
    existence at boot worth asserting explicitly here too."""

    if not path.is_file():
        raise ImageError(
            f"{path}: tmpfiles.d entry for /var/lib/thermoctl-agent/pending-restore is missing."
        )
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    entries = [
        line for line in lines if line.split()[1:2] == ["/var/lib/thermoctl-agent/pending-restore"]
    ]
    if not entries:
        raise ImageError(f"{path}: does not define /var/lib/thermoctl-agent/pending-restore.")
    fields = entries[0].split()
    if len(fields) < 5:
        raise ImageError(
            f"{path}: entry for /var/lib/thermoctl-agent/pending-restore has too few "
            f"fields: {entries[0]!r}."
        )
    _entry_type, _entry_path, _mode, uid, gid = fields[:5]
    if uid != _AGENT_UID_GID or gid != _AGENT_UID_GID:
        raise ImageError(
            f"{path}: /var/lib/thermoctl-agent/pending-restore is owned by {uid}:{gid}, "
            f"must be {_AGENT_UID_GID}:{_AGENT_UID_GID} -- this directory holds a "
            f"landlord's decrypted operational-data backup while it waits for the mover, "
            f"and is only ever written by the agent container's own uid/gid."
        )


def check_boot_partition_path_consistency(root: Path = IMAGE_DIR) -> None:
    """Checks that every consumer of the boot partition agrees on the same
    literal path (`BOOT_PARTITION_PATH`, `/boot/firmware`) -- the actual
    closure check for the amd64 boot-path gap (section 19, image/README.md's
    "Boot partition path"): the Pi image's boot partition and the amd64
    mkosi image's ESP used to be mounted at two different paths
    (`/boot/firmware` vs. `/efi`) while every consumer -- the agent's own
    defaults, `image/common/agent-compose.yml`'s bind mounts, the Wi-Fi
    importer's unit -- assumed the Pi's path unconditionally. The fix made
    the amd64 image mount its ESP at `/boot/firmware` too (`image/x86/mkosi
    .repart/00-esp.conf` relabels and re-targets the partition's
    `CopyFiles=`; `image/x86/mkosi.postinst.chroot` writes the matching
    static `/etc/fstab` line) instead of teaching every consumer a second,
    target-specific path -- so this check asserts there is, in fact, only
    ever one path to agree on, across every file that names it:

    - `agent/registration.py::DEFAULT_REGISTRATION_FILE`
    - `agent/encryption.py::DEFAULT_RECIPIENTS_FILE`
    - `image/common/agent-compose.yml`'s two boot-partition bind mounts
    - `image/common/install.sh`'s own boot-partition template placement
    - `image/x86/mkosi.postinst.chroot`'s static fstab mount target

    Also checks the two related findings from the main-session review of
    that fix (confirmed against the real Debian 13 "trixie" systemd
    source package, `debian/extra/kernel/postinst.d/zz-systemd-boot`):
    mounting the ESP *only* at `/boot/firmware` leaves it invisible to
    `bootctl`/`kernel-install`'s own hard-coded "/efi, /boot, /boot/efi"
    autodetection, so neither `systemd-boot-update.service` nor, more
    importantly, Debian's own kernel postinst hook (which gates
    `kernel-install add` on an unconditional, argument-less `bootctl
    is-installed --quiet`) would ever find it -- silently stopping every
    future kernel update from reaching the ESP. `mkosi.postinst.chroot`
    now also bind-mounts the same partition at `/efi` (asserted below)
    and pins `layout=uki` in an `/etc/kernel/install.conf.d/` drop-in
    (asserted below) instead.

    Does not re-check `thermoctl-firstboot-wifi.service`
    (`check_firstboot_wifi_unit` above already does, including the
    "no /efi left over" half of this same check) to avoid checking the
    same file's content twice for the same thing.
    """

    if str(DEFAULT_REGISTRATION_FILE) != f"{BOOT_PARTITION_PATH}/agent-registration.json":
        raise ImageError(
            f"agent/registration.py: DEFAULT_REGISTRATION_FILE is "
            f"{DEFAULT_REGISTRATION_FILE!s}, expected it under {BOOT_PARTITION_PATH!r} "
            f"(tools/check_image_config.py's own BOOT_PARTITION_PATH)."
        )
    if str(DEFAULT_RECIPIENTS_FILE) != f"{BOOT_PARTITION_PATH}/thermoctl/backup-recipients.txt":
        raise ImageError(
            f"agent/encryption.py: DEFAULT_RECIPIENTS_FILE is {DEFAULT_RECIPIENTS_FILE!s}, "
            f"expected it under {BOOT_PARTITION_PATH!r} (tools/check_image_config.py's own "
            f"BOOT_PARTITION_PATH)."
        )

    compose_path = root / "common" / "agent-compose.yml"
    compose_content = compose_path.read_text(encoding="utf-8")
    required_compose_lines = [
        f"- {BOOT_PARTITION_PATH}/thermoctl:{BOOT_PARTITION_PATH}/thermoctl:ro",
        f"- {BOOT_PARTITION_PATH}/agent-registration.json:"
        f"{BOOT_PARTITION_PATH}/agent-registration.json:ro",
    ]
    missing_compose = [line for line in required_compose_lines if line not in compose_content]
    if missing_compose:
        raise ImageError(
            f"{compose_path}: missing boot-partition mount(s) at {BOOT_PARTITION_PATH!r}: "
            f"{missing_compose!r}."
        )

    install_sh_path = root / "common" / "install.sh"
    install_sh_content = install_sh_path.read_text(encoding="utf-8")
    if f"{BOOT_PARTITION_PATH}/thermoctl" not in install_sh_content:
        raise ImageError(
            f"{install_sh_path}: does not place the boot-partition template under "
            f"{BOOT_PARTITION_PATH!r}."
        )

    postinst_path = root / "x86" / "mkosi.postinst.chroot"
    postinst_content = postinst_path.read_text(encoding="utf-8")
    if f" {BOOT_PARTITION_PATH} vfat" not in postinst_content:
        raise ImageError(
            f"{postinst_path}: does not write a static fstab line mounting the ESP at "
            f"{BOOT_PARTITION_PATH!r} -- without it, systemd-gpt-auto-generator falls "
            f"back to its own default (/efi), reopening the amd64 boot-path gap."
        )
    # Main-session review finding: bootctl/kernel-install, and in
    # particular Debian's own systemd-boot package's
    # /etc/kernel/postinst.d/zz-systemd-boot hook (which every
    # unattended-upgrades kernel update runs), only ever look for the ESP
    # at /efi, /boot, or /boot/efi -- never at BOOT_PARTITION_PATH alone.
    # Without a second, real mount of the same partition at /efi, that
    # hook's own unconditional `bootctl is-installed --quiet` gate fails
    # and it silently never calls `kernel-install add` for a new kernel.
    if f"{BOOT_PARTITION_PATH} /efi none bind" not in postinst_content:
        raise ImageError(
            f"{postinst_path}: does not bind-mount {BOOT_PARTITION_PATH!r} onto /efi -- "
            f"without it, Debian's own kernel postinst hook "
            f"(/etc/kernel/postinst.d/zz-systemd-boot) can never find the ESP, and "
            f"future kernel updates never reach it."
        )
    if "layout=uki" not in postinst_content:
        raise ImageError(
            f"{postinst_path}: does not pin layout=uki for kernel-install -- without "
            f"it, kernel-install's own layout autodetection may silently stop producing "
            f"a UKI for a future kernel update."
        )


def check_all(root: Path = IMAGE_DIR) -> None:
    """Runs all checks; raises on the first failure."""

    common = root / "common"
    packages = check_package_list(common / "packages.txt")
    if "network-manager" not in packages:
        raise ImageError("packages.txt: network-manager is required for Wi-Fi import.")
    check_docker_packages_from_official_repo(packages)
    check_docker_apt_source(common / "apt" / "docker.sources")
    check_docker_apt_preferences(common / "apt" / "preferences.d" / "docker")
    check_docker_key_fetch(common / "apt" / "fetch-docker-key.sh")
    check_udev_rule(common / "udev" / "99-zigbee-stick.rules")
    check_agent_registration_template(common / "agent-registration.empty.json")
    check_firstboot_wifi_unit(common / "thermoctl-firstboot-wifi.service")
    check_boot_partition_path_consistency(root)
    check_watchdog_unit(root.parent / "watchdog" / "thermoctl-watchdog.service")
    check_leds_unit(root.parent / "watchdog" / "cmd" / "thermoctl-leds" / "thermoctl-leds.service")
    check_restore_mover_units(
        root.parent
        / "watchdog"
        / "cmd"
        / "thermoctl-restore-mover"
        / "thermoctl-restore-mover.service",
        root.parent
        / "watchdog"
        / "cmd"
        / "thermoctl-restore-mover"
        / "thermoctl-restore-mover.path",
    )
    check_agent_compose_file(common / "agent-compose.yml")
    check_tmpfiles_entry(common / "tmpfiles.d" / "thermoctl-agent.conf")
    check_restore_staging_tmpfiles_entry(common / "tmpfiles.d" / "thermoctl-agent.conf")
    check_restore_mover_tmpfiles_entry(common / "tmpfiles.d" / "thermoctl-restore-mover.conf")


def check_firstboot_wifi_unit(path: Path) -> None:
    """Require the credential import to run from the boot mount before online waits."""

    if not path.is_file():
        raise ImageError(f"{path}: Wi-Fi import unit is missing.")
    lines = {line.strip() for line in path.read_text(encoding="utf-8").splitlines()}
    required = {
        f"ConditionPathExists=|{BOOT_PARTITION_PATH}/thermoctl/wifi.env",
        f"RequiresMountsFor={BOOT_PARTITION_PATH}",
        "Wants=NetworkManager.service",
        "After=NetworkManager.service",
        "Before=NetworkManager-wait-online.service network-online.target",
        "Type=oneshot",
        "ExecStart=/usr/local/bin/thermoctl-firstboot-wifi",
        "WantedBy=multi-user.target",
    }
    missing = required - lines
    if missing:
        raise ImageError(f"{path}: missing Wi-Fi import setting(s): {sorted(missing)!r}.")
    # The amd64 boot-path gap (image/README.md, "Boot partition path") was
    # closed by making both images mount their boot partition at the same
    # path -- a reintroduced per-target `/efi` condition or a widened
    # `RequiresMountsFor=` would silently reopen it, so both are checked
    # for and rejected explicitly, not just "the required lines are
    # present" above (which a dual-path version would also satisfy).
    forbidden_substrings = ["/efi"]
    content = path.read_text(encoding="utf-8")
    present = [s for s in forbidden_substrings if s in content]
    if present:
        raise ImageError(
            f"{path}: still references {present!r} -- the amd64 image now mounts its "
            f"ESP at {BOOT_PARTITION_PATH} too (image/x86/mkosi.repart/00-esp.conf, "
            f"image/x86/mkosi.postinst.chroot), so this unit must name exactly one "
            f"boot path, not a per-target pair."
        )


def main() -> int:
    try:
        check_all()
    except ImageError as exc:
        print(f"Image configuration invalid: {exc}", file=sys.stderr)
        return 1
    print("Image configuration plausible (not a real build -- see docstring).")
    return 0


if __name__ == "__main__":  # pragma: no cover -- just an entry point
    sys.exit(main())
