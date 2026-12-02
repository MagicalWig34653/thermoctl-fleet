"""Gateway configuration for an external Zigbee2MQTT instance (card 8B15C424).

The fleet's desired state may carry a `protocol.desired_state.Z2mExternalConfig`;
this module is the **agent's** side of it -- the part that decides whether the
values are acceptable on *this* apartment and turns them into the start
parameters (`THERMOCTL_Z2M_EXTERNAL_*`, contract of thermoctl card 24C621AA) of
the thermoctl container. Recreating the container and rolling back is
`agent.loop`'s job; nothing in here talks to Docker.

CLAUDE.md principle 5 -- the agent is the security boundary, not the cloud. A
compromised fleet must not be able to point the heating controller at a broker
of its choosing (fake room temperatures in, switching commands out), so the
agent enforces, whatever the cloud says:

* **the host must be released on the apartment**: it has to be listed in a local
  file (`DEFAULT_HOSTS_RELEASE_PATH`) that only someone with access to the base
  station can create. No file, no entry, nothing applied (fail closed). Turning
  the setting *off* never needs a release -- it only removes exposure.
* **files only from the secret directory**: `password_file` and `ca_cert` must
  lie under `SECRETS_DIR` (hard-coded, like the image sources of principle 2) and
  must already be mounted into the thermoctl container. The cloud cannot make
  the controller read another file, and it cannot create a mount.
* **no password ever**: the cloud model has no such field, and the agent never
  touches `THERMOCTL_Z2M_EXTERNAL_PASSWORD` (a locally configured direct value,
  which thermoctl lets win over the file).
"""

from __future__ import annotations

import json
from pathlib import Path

from agent.safe_io import UnsafeStateFileError, read_text_safe
from protocol.desired_state import Z2mExternalConfig

Z2M_ENV_PREFIX = "THERMOCTL_Z2M_EXTERNAL_"

# The ten variables the fleet manages. Deliberately *not* `PASSWORD`.
MANAGED_KEYS: tuple[str, ...] = tuple(
    Z2M_ENV_PREFIX + name
    for name in (
        "HOST",
        "PORT",
        "TLS",
        "CA_CERT",
        "USERNAME",
        "PASSWORD_FILE",
        "CLIENT_ID",
        "BASE_TOPIC",
        "DEVICES",
        "ALLOW_SWITCHING",
    )
)

# Hard-coded on purpose (see module docstring): a file reference from the cloud
# is only ever accepted below this directory.
SECRETS_DIR = "/run/secrets/"

# Inside the agent's already mounted, persistent data directory
# (`image/common/agent-compose.yml`), so no extra mount is needed. One host name
# or IP per line, `#` starts a comment.
DEFAULT_HOSTS_RELEASE_PATH = Path("/var/lib/thermoctl-agent/z2m-external-hosts")


class GatewayConfigRejected(Exception):  # noqa: N818 - reads better than "...Error" in logs
    """The configuration may not be applied on this apartment; `str(error)` is
    the reason that is reported back to the fleet."""


def _flag(value: bool) -> str:
    return "true" if value else "false"


def managed_env(config: Z2mExternalConfig) -> dict[str, str]:
    """The variables to set for `config`; an off config (empty host) sets none."""

    if not config.enabled:
        return {}
    env = {
        f"{Z2M_ENV_PREFIX}HOST": config.host,
        f"{Z2M_ENV_PREFIX}PORT": str(config.port),
        f"{Z2M_ENV_PREFIX}TLS": _flag(config.tls),
        f"{Z2M_ENV_PREFIX}BASE_TOPIC": config.base_topic,
        f"{Z2M_ENV_PREFIX}DEVICES": json.dumps(config.devices, ensure_ascii=False),
        f"{Z2M_ENV_PREFIX}ALLOW_SWITCHING": _flag(config.allow_switching),
    }
    optional = {
        "CA_CERT": config.ca_cert,
        "USERNAME": config.username,
        "PASSWORD_FILE": config.password_file,
        "CLIENT_ID": config.client_id,
    }
    for name, value in optional.items():
        if value is not None:
            env[f"{Z2M_ENV_PREFIX}{name}"] = value
    return env


def _key(entry: str) -> str:
    return entry.split("=", 1)[0]


def managed_env_of(current: list[str]) -> dict[str, str]:
    """The managed variables a container currently has (`Config.Env` entries)."""

    found: dict[str, str] = {}
    for entry in current:
        key, separator, value = entry.partition("=")
        if separator and key in MANAGED_KEYS:
            found[key] = value
    return found


def merge_env(current: list[str], managed: dict[str, str]) -> list[str]:
    """`current` with the managed variables replaced by `managed`; every other
    variable (including a locally set direct password) is kept as it is."""

    kept = [entry for entry in current if _key(entry) not in MANAGED_KEYS]
    return [*kept, *(f"{key}={value}" for key, value in managed.items())]


def _released_hosts(path: Path) -> set[str]:
    try:
        text = read_text_safe(path)
    except (UnsafeStateFileError, OSError, UnicodeDecodeError):
        return set()
    if text is None:
        return set()
    hosts: set[str] = set()
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip().lower()
        if entry:
            hosts.add(entry)
    return hosts


def _is_mounted(path: str, mounts: list[str]) -> bool:
    return any(path == mount or path.startswith(mount.rstrip("/") + "/") for mount in mounts)


def check_config(config: Z2mExternalConfig, *, mounts: list[str], hosts_release_path: Path) -> None:
    """Raises `GatewayConfigRejected` unless `config` may be applied here.

    `mounts` are the destination paths mounted into the thermoctl container. An
    off config is always acceptable.
    """

    if not config.enabled:
        return
    if config.host.lower() not in _released_hosts(hosts_release_path):
        raise GatewayConfigRejected(
            f"external Zigbee2MQTT host {config.host!r} is not released on this "
            f"apartment (not listed in {hosts_release_path}) -- nothing applied."
        )
    for label, path in (("password_file", config.password_file), ("ca_cert", config.ca_cert)):
        if path is None:
            continue
        if not path.startswith(SECRETS_DIR):
            raise GatewayConfigRejected(
                f"{label} {path!r} is outside {SECRETS_DIR} -- nothing applied."
            )
        if not _is_mounted(path, mounts):
            raise GatewayConfigRejected(
                f"{label} {path!r} is not mounted into the thermoctl container -- nothing applied."
            )
