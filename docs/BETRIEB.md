# Fleet operations

## Installation

Use a host with Git, OpenSSL, Docker Engine and Docker Compose with support
for `up --wait`. Clone this repository's `deploy` branch. Run the scripts from
the checkout root. The image registry must be reachable and authenticated
when the package requires it.

1. Run `./deploy/compose/setup.sh '<IMAGE_TAG>'` with a published version
   (without the release tag's `v` prefix) or the published `sha-…` tag. The
   script creates `deploy/compose/.env` with mode 0600 and a locally generated
   `FLEET_TOTP_KEY`.
2. Edit that file to set `FLEET_PUBLIC_URL` to the public HTTPS base URL and
   `FLEET_CERT_FINGERPRINT` to the public leaf certificate fingerprint in
   `sha256:<64 lowercase hex characters>` format when issuing station
   registration files. For passkeys, set
   `FLEET_WEBAUTHN_ORIGIN` to the exact HTTPS origin and
   `FLEET_WEBAUTHN_RP_ID` to its hostname. Optional settings are documented in
   [the env example](../deploy/compose/.env.example). Keep secret values in
   the local file and protect its recovery copy. `./deploy/compose/settings.sh`
   opens the file with the executable in `VISUAL` or `EDITOR` and checks Compose
   syntax. Use `--check` to validate without editing.
3. Run `./deploy/compose/update.sh`. The script initializes the data volume
   permissions, applies migrations from the selected image and waits for
   Fleet's `/healthz`.
4. Create the first UI administrator interactively and save the TOTP enrollment
   details securely.

   ```bash
   cd deploy/compose
   docker compose exec fleet python -m fleet.admin create-user '<USERNAME>'
   ```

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

## TLS reverse proxy

Forward HTTPS traffic from a host-side reverse proxy to
`http://127.0.0.1:8100`. Preserve the original Host and send
`X-Forwarded-Proto: https`. Set `X-Forwarded-For` from the actual client
address at the outer proxy, replacing client-supplied values. Set
`FLEET_UI_TRUSTED_PROXIES` to the immediate proxy peer addresses as seen inside
Fleet (which may be the Docker bridge gateway). Keep passwordless networks
unset unless that mode is deliberately configured. Disable proxy buffering
for `/v1/commands` and give its SSE connection a read timeout longer than the
configured ping interval. Keep the public certificate fingerprint current for
new registration files if the certificate changes.

## Updates and rollback

Save a database snapshot and the corresponding configuration before changing
versions. Run `git pull --ff-only`, edit `FLEET_IMAGE_TAG` in
`deploy/compose/.env` and run `./deploy/compose/update.sh`.
Use the tag from the file by leaving `FLEET_IMAGE_TAG` unset in the calling
shell. The script pulls the image, prints the registry digest, stops the old
service for migrations and waits up to 120 seconds for startup and liveness.
Run updates and restore operations one at a time. If an update fails, inspect
`docker compose ps` and `docker compose logs fleet` from `deploy/compose`.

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
