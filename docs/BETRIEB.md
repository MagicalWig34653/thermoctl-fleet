# Fleet operations

## Installation

Use a host with Git, OpenSSL, Docker Engine and Docker Compose with support
for `up --wait`. Clone this repository's `deploy` branch. Run the scripts from
the checkout root. The image registry must be reachable and authenticated
when the package requires it. Settings live in `./.env` in the project folder,
the checkout root, like Todolino and Timetrack (server rulebook ENV-WURZEL);
there is no env file in `deploy/compose/` any more.

1. Run `./deploy/compose/setup.sh '<IMAGE_TAG>'` with a published version
   (without the release tag's `v` prefix) or the published `sha-…` tag. The
   script creates `./.env` from the compose block of
   [`.env.example`](../.env.example) with mode 0600 and a locally generated
   `FLEET_TOTP_KEY`. At a terminal it also asks for an external MariaDB and
   the mail server; passwords are typed hidden and nothing has to be edited in
   by hand. Change a secret later with
   `./deploy/compose/settings.sh --secret DB_PASSWORD` (or
   `FLEET_ALERT_SMTP_PASSWORD`, `FLEET_ALERT_WEBHOOK_URLS`), then `update.sh`.
   A new database password has to be set in MariaDB as well before `update.sh`
   (`ALTER USER 'fleet'@'%' IDENTIFIED BY '<new password>';`), otherwise the
   start fails.
2. Edit that file to set `FLEET_PUBLIC_URL` to the public HTTPS base URL and
   `FLEET_CERT_FINGERPRINT` to the public leaf certificate fingerprint in
   `sha256:<64 lowercase hex characters>` format when issuing station
   registration files. For passkeys, set
   `FLEET_WEBAUTHN_ORIGIN` to the exact HTTPS origin and
   `FLEET_WEBAUTHN_RP_ID` to its hostname. Optional settings are documented in
   [the env example](../.env.example). Keep secret values in
   the local file and protect its recovery copy. `./deploy/compose/settings.sh`
   opens the file with the executable in `VISUAL` or `EDITOR` and checks Compose
   syntax. Use `--check` to validate without editing. The public
   address, proxies, fingerprint, passkey name and alert channels can also be
   changed in the web UI (Einstellungen); a non-empty value in the file takes
   precedence and locks the field there.
3. Run `./deploy/compose/update.sh`. The script initializes the data volume
   permissions, applies migrations from the selected image and waits for
   Fleet's `/healthz`.
4. Create the first UI administrator interactively and save the TOTP enrollment
   details securely.

   ```bash
   docker compose --env-file .env -f deploy/compose/compose.yaml exec fleet python -m fleet.admin create-user '<USERNAME>'
   ```

## Database: SQLite (default) or external MariaDB

With Docker Compose, SQLite in the data volume is the default and needs no
further setup. With Docker Swarm, `setup.sh` asks for an external MariaDB
first (`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, password as Docker secret,
no TLS; [SWARM.md](SWARM.md), "Externe MariaDB"). Fleet
also runs on an external MariaDB server (10.6 or newer; tested with 11.4
LTS). PostgreSQL is tested in CI as well, but the image ships only the
MariaDB driver (`psycopg` is the `postgresql` extra). Plain MySQL is refused
at startup. Prepare the
database once on the server, with a password from your own secret store:

```sql
CREATE DATABASE fleet CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin;
CREATE USER 'fleet'@'%' IDENTIFIED BY '<password>';
GRANT ALL PRIVILEGES ON fleet.* TO 'fleet'@'%';
```

With Docker Compose, `setup.sh` asks for this server and builds
`FLEET_DATABASE_URL` itself (the password URL-encoded). `update.sh` then applies the
migrations to MariaDB. Fleet sets strict mode, UTC and the binary
`utf8mb4_nopad_bin` comparison on every connection itself, see
`fleet/db_dialect.py`. Keep the data volume: apartment backups and diagnostic
bundles stay files. The SQLite scripts `backup-db.sh` and `restore-db.sh`
refuse a MariaDB URL; back up with
`mariadb-dump --single-transaction --routines fleet` instead, together with the
matching `FLEET_TOTP_KEY`. Moving existing SQLite data to MariaDB is not
automated.

## Two independent addresses: main path and fallback path

A base station can know **two** fleet addresses that share no single point of
failure: another domain/TLD, another DNS provider, another host or location,
another IP network. Both go in `agent-registration.json` on the card (flash
tool: `--fallback-fleet-address` plus `--fallback-certificate-fingerprint`, or
the two optional fields of the wizard). The fallback address comes **only**
from that file -- the cloud and commands can never set or change it (security
principle 5).

What you have to run for the second path:

- A second host (or the same service behind a second, independent entrance)
  with its **own** TLS certificate -- its own pin, its own name. The same name on
  another port is refused (not independent). Same URL path prefix on both.
- The same fleet service behind it (same database, so a heartbeat arriving on
  either path lands in one place), `GET /healthz` reachable without a token.
- Both certificates renewed in time: the agent pins each path's own
  fingerprint, so a certificate change on either path needs the matching pin on
  the devices *before* it goes live (two-step rotation, like the main path).
- Cost: one more small host/entrance plus a second domain with its own DNS
  provider. No second database.

How the agent switches (fixed rules, `agent/endpoints.py`): three failed
requests in a row (connection, timeout, pin error, 502/503/504 -- never
401/403) switch to the fallback, but only after its own `/healthz` check with
its own pin succeeds. It returns to the main path after three good checks (one
per minute) and at least five minutes on the fallback. While everything is
fine the fallback is checked every 15 minutes, so it cannot rot unnoticed.
The apartment's technical tab shows "Hauptweg" / "Ersatzweg aktiv" and the
state of the other path. A restart during an outage starts on whichever path
answers.

**WireGuard hub (not built yet, section 14):** when the tunnel exists, the
base station gets a second endpoint with its **own identity** (own public key,
own address) for the second path -- never the same key behind a second name,
and still no private key in the cloud. This document only fixes the
requirement; there is no code for it yet.

## External Zigbee2MQTT instance (gateway configuration, card 8B15C424)

The fleet can hold the connection to an *external* Zigbee2MQTT instance for an
apartment (technical tab, "Sollzustand bearbeiten", section "Externe
Zigbee2MQTT-Instanz"): broker, port, TLS, base topic, device allow-list and
whether switching is allowed. The agent turns it into the thermoctl container's
start parameters `THERMOCTL_Z2M_EXTERNAL_HOST`, `_PORT`, `_TLS`, `_CA_CERT`,
`_USERNAME`, `_PASSWORD_FILE`, `_CLIENT_ID`, `_BASE_TOPIC`, `_DEVICES`,
`_ALLOW_SWITCHING` (contract of thermoctl card 24C621AA) and recreates that
container with the same image. **The password is never transmitted**, only the
path of a file on the base station.

Three things have to be prepared on the base station -- the agent refuses
(fail closed, reported back to the fleet) otherwise, whatever the cloud says:

1. **Release the broker host**: one host name or IP per line (`#` comments) in
   `/var/lib/thermoctl-agent/z2m-external-hosts`. No file, no entry, nothing is
   applied. Only someone with access to the base station can create it.
2. **Secret files below `/run/secrets/`** (`password_file`, `ca_cert`) and
   **mounted into the thermoctl container** (the agent cannot add mounts).
3. The usual preconditions of any change: `pilot_mode`, update window,
   outdoor temperature, healthy services.

Things to know:

- The effect starts with the container restart the agent does itself; the
  thermoctl service is briefly down. If the new container is not healthy in
  time the agent restores the previous configuration and reports a rollback.
  That revision is **not retried**; a new revision (any edit) is.
- A directly set `THERMOCTL_Z2M_EXTERNAL_PASSWORD` is never touched by the
  agent and wins over the password file (thermoctl's rule).
- "Nicht von Fleet verwaltet" leaves the local configuration alone,
  "Ausdrücklich aus" removes the ten variables (needs no release).
- An agent restart during the health wait is not persisted: the next revision
  check starts over and compares the container's variables with the desired
  ones (idempotent).

## External thermoctl instances: backups (card 6ADE9278, step 2)

A paired external instance (Home Assistant add-on, see "Externe Instanzen" in the UI)
can upload an **encrypted** backup of its own data. The fleet only stores and hands
out the ciphertext; the age key stays with the owner, so the fleet cannot read or
restore it (a backup holds rooms and schedules, i.e. tenant data).

- **Instance side (what the add-on must do):** encrypt the export with the owner's
  age public key (`age -r age1... export.json > export.age`), then
  `POST /v1/external/backups?content_hash=<sha256 of the file>` with the file as raw
  body and `Authorization: Bearer <token>`. A body that is not an age file is refused
  (`422`). Regularly (recommended: daily) and whenever `GET /v1/external/backups/request`
  answers `{"requested": true}` (the landlord pressed "Backup jetzt"; the next upload
  clears it; the instance may ignore it).
- **Retention:** per instance the newest backup of each of the last 14 days plus one
  per week for the 8 weeks before that (same rule as the apartment backups; runs in
  the existing retention loop, `FLEET_BACKUP_RETENTION_INTERVAL_S`). Ending the
  connection (landlord or owner) deletes all backups of that instance.
- **Overdue marker:** `FLEET_EXTERNAL_BACKUP_STALE_AFTER_S` (default 36 h).
- **Storage:** blobs under `FLEET_BACKUP_STORAGE_DIR/external-<id>/`, metadata in
  `external_backups` (migration 0022). The directory is part of the normal backup of
  the fleet host.
- **Restore test (owner):** download the `.age` file from the instance's backup page
  (permission `backups.manage`) and run `age -d -i key.txt file.age`. The automated
  version is `tests/test_external_backups_e2e.py::
  test_restore_download_decrypts_to_the_original_and_is_useless_without_the_key`.

### Not yet built: move to a hardware gateway (step 3)

Needs the instance side first. Planned: the owner downloads the backup and imports it
on the gateway with their key; transferable are rooms, schedules, device assignment and
Matter/MQTT settings; **not** transferable is the Zigbee pairing when the coordinator
differs (devices must be re-paired, the guide lists the steps). The fleet never sees the
key, so the import runs on the gateway/owner side, not in the cloud.

## Heartbeat: access to thermoctl

The agent reads thermoctl with `GET /api/v1/health` (thermoctl newer than 0.29.0).
Issue a thermoctl API token with the right `health.read` -- plus `control.probe` if the
control probe of thermoctl-fleet-mcp should work on this gateway (thermoctl with
`/api/v1/control-probe`; without the right, the probe answers "Werkzeug fehlgeschlagen")
-- and nothing else, put it into
`<data-dir>/thermoctl-token` (mode 0600), or set `--thermoctl-token-file`; the address is
`--thermoctl-url` / `THERMOCTL_URL`. Without it the heartbeat still arrives and says
"thermoctl erreichbar: Nein". The prepared base station image issues and renews this
token itself (`thermoctl-agent-token.timer`, after thermoctl's own first setup); the
manual step is only needed for self-built devices.

## Signierdienst einrichten

Ohne den Signierdienst erteilt der Wartungszugang keine Freigabe.

1. Schlüssel erzeugen und Dienst starten: `python -m fleet.maintenance_signer keygen --out <Datei>`,
   dann `python -m fleet.maintenance_signer serve --key <Datei> --audit-log <Datei>`.
   Für `serve` muss `FLEET_MAINTENANCE_SIGNER_TOKEN` gesetzt sein (mindestens 24 Zeichen).
2. Beim Fleet-Server `FLEET_MAINTENANCE_SIGNER_URL` (Adresse des Signierdienstes) und
   denselben `FLEET_MAINTENANCE_SIGNER_TOKEN` setzen (`deploy/compose/.env.example`).

## TLS reverse proxy

Forward HTTPS traffic from a host-side reverse proxy to
`http://127.0.0.1:8100`. Preserve the original Host and send
`X-Forwarded-Proto: https`. Set `X-Forwarded-For` from the actual client
address at the outer proxy, replacing client-supplied values. Set
`FLEET_UI_TRUSTED_PROXIES` to the immediate proxy peer addresses as seen inside
Fleet (which may be the Docker bridge gateway). Disable proxy buffering
for `/v1/commands` and give its SSE connection a read timeout longer than the
configured ping interval. Keep the public certificate fingerprint current for
new registration files if the certificate changes.

## Moving an existing installation to ./.env

Older checkouts kept the Compose settings in `deploy/compose/.env`. The
scripts no longer read that file: while it is there they stop, so that no
empty installation appears by accident. After `git pull --ff-only`, run
`mv deploy/compose/.env .env` in the checkout root; Fleet keeps running,
nothing restarts. If both files exist the scripts stop until only `./.env`
remains. Way back to an older checkout:
move the file back first (`mv .env deploy/compose/.env`), then reset the
operation files; the old scripts only look in `deploy/compose/`.

## Updates and rollback

Save a database snapshot and the corresponding configuration before changing
versions. Run `git pull --ff-only`, edit `FLEET_IMAGE_TAG` in
`./.env` and run `./deploy/compose/update.sh`.
Use the tag from the file by leaving `FLEET_IMAGE_TAG` unset in the calling
shell. The script pulls the image, prints the registry digest, stops the old
service for migrations and waits up to 120 seconds for startup and liveness.
Before it stops anything it prints "Was ist neu:", the entries between the
running image (that of the existing `fleet` container, also a stopped one; no
container means a fresh install without a list) and the pulled image (label `org.thermoctl-fleet.changes`, one line per
commit, no tests, CI or docs); an image without the label gets a hint and the
update goes on.
Run updates and restore operations one at a time. If an update fails, inspect
`docker compose --env-file .env -f deploy/compose/compose.yaml ps` and `... logs fleet` from the checkout root.

For rollback, set the previous image tag. If the schema changed or its
compatibility with the old image is uncertain, restore the pre-update
snapshot with its matching configuration before running the old image.
A restore rewinds the database to the snapshot time. Take a separate
snapshot of the current data first if it needs to be preserved.

## Fleet database backup and restore

Run `./scripts/backup-db.sh /protected/path/new-snapshot.sqlite3` with a new
destination outside the checkout. The script uses SQLite's online backup API
and writes a mode-0600 snapshot. For a new host, recover the original `.env`
before restoring.

Run `./scripts/restore-db.sh --replace /protected/path/snapshot.sqlite3`
from the checkout root. The script pulls the selected image, stops Fleet,
checks snapshot integrity and replaces the SQLite contents. It leaves Fleet stopped. Run
`./deploy/compose/update.sh` with a compatible image and the TOTP key that was
used when the snapshot was taken. Fleet rotates its SSE resume epoch on startup.

The snapshot covers the service database. Preserve the volume's
`apartment-backups` and `diagnostic-bundles` directories separately if needed,
with the service stopped when taking a coordinated snapshot. Keep the matching
`.env` in separate protected storage. Keep the named volume during routine
maintenance.

From a source checkout, run `python3 scripts/check-deploy.py` to verify the
export allowlist, environment template and known secret patterns.
