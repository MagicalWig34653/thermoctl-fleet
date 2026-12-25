# image/common/ -- what both images share (section 19.3)

Everything here applies unchanged to `image/pi/` and `image/x86/`. The
reason is section 19.1: Raspberry Pi OS is Debian, so it needs no second
version of package names, units, or update rules -- just the same core step
twice, "take a finished Debian, apply this to it".

| File/folder | Purpose |
|---|---|
| `packages.txt` | Packages both images install (container runtime, time sync, hardware watchdog, `unattended-upgrades`, log2ram, udev, WireGuard tools) -- the container-runtime packages come from `apt/`, not from Debian's own archive, see below |
| `apt/docker.sources` | Docker's official apt repository (deb822, `Signed-By:` a keyring, not a system-wide `apt-key add`), suite `trixie` for both targets |
| `apt/preferences.d/docker` | Apt pinning restricting that repository to exactly `docker-ce`, `docker-ce-cli`, `containerd.io`, `docker-compose-plugin` -- no other package may come from it |
| `apt/fetch-docker-key.sh` | Fetches Docker's signing key and verifies its fingerprint (pinned in the script) before installing it as the keyring `docker.sources` trusts -- run before `apt-get update` picks up that repository |
| `udev/99-zigbee-stick.rules` | Fixed device name for the Zigbee radio stick, so it is not `ttyUSB0` once and `ttyUSB1` after a reboot |
| `unattended-upgrades/` | Security updates automatically, reboot only within the maintenance window |
| `agent-registration.empty.json` | Template for the boot partition (sections 15.3, 19.5) -- the fields from `protocol.registration.AgentRegistrationFile`, empty, until the preparation tool fills them when writing the image |
| `agent-compose.yml` | Fixed run configuration for the agent container (P5.6, cross-review R5; volumes corrected to directory mounts by the P5.7 hot-fix, see `docs/STATUS.md`) -- shipped at `/etc/thermoctl-agent/compose.yml`, **owner/mode `root:root 0644`** (`install -m 0644 image/common/agent-compose.yml /etc/thermoctl-agent/compose.yml`), the watchdog's `-runtime-compose` default; the watchdog only tags a digest and re-applies this file, never edits or generates one (section 13's "no arbitrary compose files" is about what the cloud may hand the agent, not about this fixed, locally shipped one). Readable by the watchdog user (group `docker`, per `watchdog/thermoctl-watchdog.service`'s own `User=`/`Group=`) and by `docker compose` itself (invoked as root or via the `docker` group, per the container runtime); writable by nobody but root, the same as any other file this image ships that only ever changes with an image update. Since P5.5a, also bind-mounts (all three **read-only**) the boot-partition backup-recipients file's directory, thermoctl's data directory, and Zigbee2MQTT's data directory -- see below. |
| `thermoctl/` | thermoctl on the gateway (card 8ACFE50A): `thermoctl.service` runs `thermoctl-start` at every boot (secret key once per device into `/etc/thermoctl-agent/thermoctl.env`, 0600 root; then `docker compose up -d --pull never --no-recreate thermoctl` from the same `compose.yml`). `thermoctl-agent-token.timer` runs `thermoctl-agent-token` every 10 min: after thermoctl's first setup it issues a token with only `health.read` and writes `/var/lib/thermoctl-agent/thermoctl-token` (0600, uid 10002); a revoked or invalid token is replaced on the next run. See the section below. |
| `tmpfiles.d/thermoctl-agent.conf` | `systemd-tmpfiles` snippet (P5.7 hot-fix) recreating `/run/thermoctl-agent` on every boot, installed as `/etc/tmpfiles.d/thermoctl-agent.conf` -- `agent-compose.yml`'s bind mount for that directory needs it to exist before the container starts |

## Second fleet address (card B307C101)

`agent-registration.json` may carry `fallback_fleet_address`: a second, independent way
to the fleet service, written by the preparation tool and **never taken from
the cloud**. Rules and operation: `docs/BETRIEB.md`, "Two independent
addresses". `agent-registration.empty.json` keeps the two required fields --
the optional one is only present when set.

## External Zigbee2MQTT instance (card 8B15C424)

The fleet's desired state may name an external Zigbee2MQTT broker for the
thermoctl container. The agent applies it only if the host is listed in
`/var/lib/thermoctl-agent/z2m-external-hosts` (inside the agent's existing data
mount, created by hand on the base station) and `password_file`/`ca_cert` lie
below `/run/secrets/` and are mounted into the thermoctl container. Details:
`docs/BETRIEB.md`, "External Zigbee2MQTT instance".

## Backups (P5.5a, sections 15.1, 15.3)

`/boot/firmware/thermoctl/backup-recipients.txt` -- the landlord's two age
recipients (the everyday key and one offline key, project owner decision
2026-09-26/27), one per line, `#`-comments allowed, written onto the boot
partition **by the preparation tool** (section 19.5, alongside
`agent-registration.json`) when the image is prepared -- **never taken
from the cloud**, the same "hard-coded on the device" reasoning CLAUDE.md's
security principle 2 already applies to the image source list. The
preparation tool's own section 19.5 step therefore gains one more line:
after writing `agent-registration.json`, also write this file with the
two recipients the landlord already holds (a `age1...` public key each --
never a private key, principle 3) -- format and validation are documented
in full in `agent/encryption.py`'s own module docstring, the single source
of truth this README intentionally does not repeat verbatim.

`agent-compose.yml` mounts that file's directory, plus thermoctl's and
Zigbee2MQTT's own data directories, **read-only** into the agent
container -- `/var/lib/thermoctl` (thermoctl's SQLite database) and
`/var/lib/zigbee2mqtt` (Zigbee2MQTT's `database.db`/
`coordinator_backup.json`) are this repository's own chosen convention,
overridable per deployment via `python -m agent run`'s own
`--thermoctl-db-file`/`--zigbee2mqtt-dir` CLI arguments. thermoctl itself
writes there (see below); a compose service for Zigbee2MQTT does not exist
yet.

## thermoctl on the gateway (card 8ACFE50A)

- **One compose file, two services.** `agent-compose.yml` also carries
  `thermoctl`, so both share the project network and the agent reads
  `http://thermoctl:8000` (`THERMOCTL_URL`). No host network for the agent,
  thermoctl's port only on loopback (`127.0.0.1:8000`, setup page over the
  USB-C tunnel). The watchdog still names only `agent`.
- **Sign-in cookies** are not marked `Secure`: the page is plain http on
  `127.0.0.1`, reached only through the SSH tunnel, and WebKit browsers would
  drop a `Secure` cookie there. thermoctl binds `0.0.0.0` inside its container
  and therefore warns "THERMOCTL_SECURE_COOKIES ist aus" at every start; on
  the gateway this is expected. Publishing the port beyond loopback needs TLS
  and `THERMOCTL_SECURE_COOKIES=true`.
- **Data** in `/var/lib/thermoctl` (thermoctl's `/data`, SQLite
  `thermoctl.db`), the directory the agent's backup reads read-only.
- **Token order:** image flashed, thermoctl starts empty, the technician
  runs thermoctl's setup (first administrator). At most 10 minutes later the
  timer issues the agent's token; until then the heartbeat reports
  `reachable=false` ("thermoctl nicht erreichbar"). Owner of the token is
  the first active user holding `health.read`; thermoctl's audit log shows
  "Token 'thermoctl-fleet-agent' für den Fleet-Agenten ausgestellt"
  (source `system`).
- The Pi image ships both containers: `save-images.sh` writes one archive per
  image at build time and `thermoctl-preload.service` loads them on the first
  boot, tagged `:current`. **Still open:** the x86 image does not ship them yet.

## First boot (card E66885D2)

`thermoctl-register.service` reads `agent-registration.json` from the boot
partition, runs `python -m agent register` in the agent container, retries until
the network and Fleet answer, overwrites the code afterwards and starts the
agent. It never logs the code. The verification code the landlord types into
Fleet is in its journal (USB-C console, "View logs", "Fleet registration").

Restore (section 15.2 step 4, "the landlord enters the decryption key once
in the fleet UI") is **P5.5b**, not yet built -- see `docs/STATUS.md`.

**The watchdog's systemd unit deliberately does not live here**, but with
its code at
[`../../watchdog/thermoctl-watchdog.service`](../../watchdog/thermoctl-watchdog.service).
A copy in two places in the same repository would be exactly the kind of
double maintenance this repository avoids everywhere else (see `README.md`,
"One repository, two images"); the build step in `pi/` and `x86/` instead
copies it from there into the image. The status-LED program's unit
(section 23, P5.7 -- a separate small program next to the watchdog, see
`docs/specification.md` section 23's "Decided afterward") follows the
same rule, with its code at
[`../../watchdog/cmd/thermoctl-leds/thermoctl-leds.service`](../../watchdog/cmd/thermoctl-leds/thermoctl-leds.service).

## Docker's official apt repository, not Debian's (decision, 2026-09-27)

The P5.E local end-to-end run (`docs/STATUS.md`) found that
`docker.io`/`docker-compose-v2` (what `packages.txt` used to list) do not
give a working `docker compose` (v2, with a space) on Debian 13 "trixie" at
all -- `docker-compose-v2` does not exist as a package there, and Debian's
own `docker-compose` only ever ships the legacy hyphenated v1 script, never
the subcommand `watchdog/runtime.go` invokes
(`execCommand(r.bin, "compose", ...)`). The project owner decided (same
date) to install `docker-ce`, `docker-ce-cli`, `containerd.io`,
`docker-compose-plugin` from Docker's own official apt repository instead,
with security updates continuing to come in via apt like everything else in
this image -- not a static binary download, not a workaround confined to
the test environment.

**Build step order** (both `image/pi/` and `image/x86/`, exactly the same
either way, per the shared-recipe reasoning above):

1. Install `ca-certificates` from `packages.txt` (needed for the HTTPS
   fetch in the next step).
2. Run `apt/fetch-docker-key.sh` as root -- fetches Docker's signing key
   and verifies its fingerprint (pinned in the script,
   `9DC858229FC7DD38854AE2D88D81803C0EBFCD88`) before installing it at
   `/etc/apt/keyrings/docker.asc`. Refuses (non-zero exit) on a mismatch;
   the build must not continue past that point.
3. Place `apt/docker.sources` at `/etc/apt/sources.list.d/docker.sources`
   and `apt/preferences.d/docker` at `/etc/apt/preferences.d/docker`
   (`install -m 0644` for both -- plain configuration files, not secrets).
   The preferences file pins everything else from `download.docker.com` to
   `Pin-Priority: -1` (apt's own "never installed", not merely
   deprioritized -- a low-but-positive value would still let a
   Docker-repo-only package through) and the four packages named below to
   `600`.
4. `apt-get update`.
5. Install the four Docker-repo packages with
   `apt-get install --no-install-recommends docker-ce docker-ce-cli
   containerd.io docker-compose-plugin` -- **`--no-install-recommends` is
   required here**, not optional: `docker-ce` itself `Recommends:
   docker-ce-rootless-extras` and `docker-buildx-plugin`, and without this
   flag apt would pull both in even though neither is listed in
   `packages.txt`. This is the first of two independent lines of defense;
   the `-1` pin from step 3 is the second, in case this flag is ever
   dropped from the build step by mistake.
6. Install the rest of `packages.txt` (everything that is not one of the
   four Docker-repo packages) the normal way -- apt's own dependency
   resolution pulls these from Debian's archive, never from
   `download.docker.com` (the `-1` pin forecloses that regardless).
7. **Only after this**, per section 19.3's `DOCKER_GID` step below: the
   `docker` group did not exist before `docker-ce` was installed in step 5,
   so `getent group docker` has nothing to read before then.

`docker-buildx-plugin` and `docker-ce-rootless-extras` are deliberately
**not** installed: the base station never builds an image (section 19.3's
"Agent image already preloaded" -- `docker pull`/`docker load` at build
time, not a `docker build` at runtime) and never runs Docker rootless, so
neither buys anything here -- and per step 5/6 above, neither is pulled in
by accident either.

## What else belongs in both images per section 19.3

Not yet laid out as a file here, because it is not a plain configuration
file but needs a real build step (see `docs/STATUS.md`):

- Container runtime and hardware watchdog **enabled** (not just installed).
- Agent image already preloaded (`docker pull`/`docker load` during the
  build, not at runtime), and thermoctl's image the same way, tagged
  `thermoctl:current` (card 8ACFE50A, `agent-compose.yml`).
- WireGuard **installed but not configured** (section 14).
- No SSH password access; keys are deposited during preparation or not at
  all (section 19.3). Implemented as technician access over the USB-C
  gadget and console only, see [`technician/README.md`](technician/README.md).
- **`/var/lib/thermoctl-watchdog` created and owned by uid/gid 10002**
  (P5.7 hot-fix, `docs/STATUS.md`) -- matching `docker/Dockerfile.agent`'s
  pinned `agent` user/group exactly, the same requirement
  `tmpfiles.d/thermoctl-agent.conf`'s own comment states for
  `/run/thermoctl-agent` (that one is enforced by this repository's own
  `tools/check_image_config.py::check_tmpfiles_entry`; this one is not
  yet, since the directory is created once at image build time, section
  17 "Fallback without a proven revision", not by a checked-in file --
  do not rediscover this the way P5.7's cross-review had to).
- **`/etc/thermoctl-agent/.env` with `DOCKER_GID=<gid>`** (P5.7 hot-fix,
  round 2, `docs/STATUS.md`), generated once during this same build step
  with `DOCKER_GID=$(getent group docker | cut -d: -f3)` -- run *after*
  `docker-ce` (from Docker's official apt repository, see "Docker's
  official apt repository" above) is installed, since that package is what
  creates the `docker` group in the first place --
  `agent-compose.yml`'s `group_add: ["${DOCKER_GID:?...}"]` reads this
  file automatically (`docker compose` loads `.env` from the compose
  file's own directory), and fails loud rather than starting the agent
  without access to the Docker socket it was bind-mounted for. Same
  owner/mode as `compose.yml` itself, **`root:root 0644`** (e.g. `install
  -m 0644 /dev/null /etc/thermoctl-agent/.env` followed by writing the one
  `DOCKER_GID=` line) -- readable by whichever user runs `docker compose`
  for the same reason `compose.yml` must be, writable by nobody else. Not
  a secret (a group id, not a credential), so plain `root:root 0644` is
  enough; no reason to restrict read access the way `agent/registration
  .py`'s private-key file does.


## Zigbee-Netzkarte

The gateway agent reads `/var/lib/thermoctl/zigbee-topology.json` through the
existing read-only data mount. Configure the local thermoctl container to write
to the same directory with `THERMOCTL_FLEET_ZIGBEE_SNAPSHOT`. For example, when
the host's `/var/lib/thermoctl` is mounted at `/data` in thermoctl, set the value
to `/data/zigbee-topology.json`. The directory must be writable by thermoctl and
searchable by the agent. Use `--zigbee-snapshot-file` for another local path.

The agent forwards the latest file with the same registered gateway credentials
as the rest of the agent API. It retries failed sends on the next 120-second interval.
Fleet displays the time of the Zigbee scan and marks a snapshot stale after two hours.

Neither the image nor the agent sets `THERMOCTL_FLEET_ZIGBEE_SNAPSHOT`; the agent
also never reconfigures the thermoctl container. Until the variable is set, the
apartment page says
"Diese Basisstation meldet sich, hat aber noch keine Netzkarte geschickt", and the
"Zigbee-Netz" page lists the apartment under "Ohne Netzkarte": not graded as
weak, medium or good (that page grades by the map's LQI only), with just the raw
value of the earlier measure (0 to 100) next to it. Both texts name the same two causes and the same
next step (the UI links to docs/EINRICHTUNG.md, "Zigbee-Netzkarte einschalten"):

1. The map is not switched on at the gateway: set
   `THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json` in the thermoctl
   container of the gateway (`/data` in the container is the gateway's
   `/var/lib/thermoctl`) and recreate that container (a restart does not apply it;
   commands in `docs/EINRICHTUNG.md`).
2. The first hourly scan is still pending: thermoctl writes the file after its
   next Zigbee scan, and the agent forwards it within 120 seconds. Allow
   up to an hour before looking for another cause.

A gateway that has never reported is listed under "Keine Angabe" on the
"Zigbee-Netz" page with "hat sich noch nie gemeldet". There the map setting
cannot be the cause yet: check the gateway's setup first (power, internet,
registration), as the apartment page says.
