# Rust port of thermoctl-fleet

Python and Go remain in production; nothing here is deployed or built into an image.

One owner per folder:

| Folder | Status | Content |
| --- | --- | --- |
| `crates/protocol` | exists | Shared types of the fleet-agent contract (port of `protocol/`). A change here is its own small commit. |
| `crates/server` | device side, login, maintenance access | Fleet server: database layer, device API, background jobs, login and permissions, maintenance access and its signer. Web interface, external API and the MCP endpoint are not ported or mounted. |
| `crates/agent` | ported, not shipped | Gateway agent. Remote access (maintenance shell) is reviewed on its own. |
| `crates/watchdog` | ported | No dependency at all (not even `fleet-protocol`), no network, stays small (CLAUDE.md principle 6). |
| `crates/leds` | ported | Status LEDs. No dependency. |
| `crates/restore-mover` | ported | Restore mover. `rustix` for `openat` on held directory descriptors. |

The planned crates are plans; they do not exist yet. `thermoctl` and fleet share no crate
across repositories: the shared part is fixtures.

## Conformance with the Python contract

`fixtures/protocol/*.json` is produced by running the real pydantic models
(`tools/rust_protocol_fixtures.py --write`, never edited by hand). A pytest test runs
`--check`, so a Python change that drifts turns red; `crates/protocol/tests/conformance.rs`
runs every case. `AgentRegistrationFile` ignores the two
certificate fingerprints of older files, as Python does.
Known difference: a grant time that falls after the year 9999 once converted to UTC is
rejected here and accepted by Python.

Both deserializing and serializing validate. Parse errors name the type but never quote
the input, and `Debug` leaves out secrets, shell output and log lines
(`crates/protocol/tests/safety.rs`).

## Conformance with the Go programs

`crates/{watchdog,leds,restore-mover}` port `watchdog/`. Their tests include the Go tests and
the contracts in `fixtures/watchdog/` (see `SOURCE.md` there). `check_go_parity.sh` builds the
Go programs and runs both on the same generated directories, including a SIGKILL before every
file-changing system call of the restore mover (x86_64 Linux, needs Go). CI runs it (`go-parity`).

The restore mover reads the manifest more strictly than Go: a lone surrogate escape, nesting
deeper than 128, an out-of-range number in an unknown field and `-0` as a size are malformed.

## The gateway agent

`crates/agent` (`thermoctl-agent`) does what `python -m agent` does, with the same wire format
and the same files in the data directory, so that either can take over from the other.
Recorded cases in `crates/agent/fixtures/` come from running the Python modules
(`fixtures/generate.py`, from the repository root). `e2e/parity.py` runs the Python fleet server
on 127.0.0.1 against both agents on one data directory; CI runs it (`agent-parity`), and it can
be started by hand (x86_64 Linux, needs the `dev,fleet,agent` extras):

    PYTHONPATH=. python rust/crates/agent/e2e/parity.py rust/target/debug/thermoctl-agent

Intended differences: no proxy from the environment and no redirects; the restore archive is
read more strictly; a command stream event is limited to 4 MiB; Ed25519 signatures of grants
are verified strictly; a `registration_pending` whose id is not a string is ignored.

## Checks

    cargo fmt --check
    cargo clippy --locked --all-targets -- -D warnings
    cargo test --locked

## Fleet server (`crates/server`)

It runs on the schema the Alembic migrations create, creates and migrates nothing, and refuses
to start on a revision it does not know (`SCHEMA_REVISION` in `src/db/mod.rs`). The environment
variables are the Python service's.

**Every new Alembic migration needs a step in this crate, in the same change:** run
`python crates/server/tools/schema.py --write` (from the repository root) and set
`SCHEMA_REVISION` to the new revision. CI fails otherwise.

Passkeys are checked by `webauthn-rs-core`, those with an Ed25519 key by `src/auth/passkey_ed25519.rs`.
Stricter than Python: an answer given inside a foreign frame (`crossOrigin`) and RSA keys other
than 2048 bits are refused. At most eight password checks run at once; more of them wait.

Under `/ui` the login, the invitation link, the own account and the user administration are
ported; their pages are placeholders until the templates are. `FLEET_TOTP_KEY` opens the stored
authenticator secrets, as in Python.

    fleet-server [--host ADDRESS] [--port PORT]
    fleet-server run-once JOB [--now 'YYYY-MM-DD HH:MM:SS']

Comparison with the Python server, from the repository root:

    FLEET_RUST_SERVER_BIN=$PWD/rust/target/debug/fleet-server \
        python -m pytest --no-cov rust/crates/server/tests/parity

`test_ui_browser.py` in there needs Playwright with Chromium (`pip install -e ".[docs]"`) and is
skipped without.

### Maintenance access

`src/maintenance/` and `src/store/maintenance.rs`; security note in `crates/server/MAINTENANCE.md`.
`fleet-server` serves the device routes and stream events. Grant issuing, tokens and the MCP tools
are functions that login and the MCP part mount later. The signer is its own binary:

    fleet-maintenance-signer keygen --out FILE
    fleet-maintenance-signer serve --key FILE --audit-log FILE [--host ADDRESS] [--port PORT]

The parity tests also need the signer and the test driver
(`cargo build -p fleet-server --bins --examples`); `tools/maintenance_tools.py --write` records the
MCP tool schemas. For the Rust agent's run, copy `tests/parity/rust_agent_harness.rs` into
`crates/agent/examples/`, build it and set `FLEET_RUST_AGENT_HARNESS`.

Stricter than Python: a `float()` of non-ASCII digits is refused; a second answer or a second
revocation cannot slip in concurrently; the MCP body must be UTF-8 JSON without `NaN`; the signer
reads only unencrypted PKCS#8 keys without the public part and only an array of classes in its log.

The existing Python HTTP tests, answered by the Rust server (also a CI job):

    FLEET_RUST_SERVER_BIN=$PWD/rust/target/debug/fleet-server \
        python rust/crates/server/tests/parity/forwarded.py -n 4

`tests/parity/forwarded.py` lists the files that run and, with the reason for each, the tests
that cannot pass in this setup. Those are strict expected failures: one that starts passing
turns the run red, as a new failure does. One test of the system alarms is skipped instead, because
its result depends on timing. `test_fleet_maintenance.py`, `test_external_instances_e2e.py` and
`test_external_backups_e2e.py` are left out: the server has no maintenance or external API yet.
`FLEET_TEST_DATABASE_URL` selects MariaDB or PostgreSQL for both kinds of test.
