# Rust port of thermoctl-fleet

Python and Go remain in production; nothing here is deployed or built into an image.

One owner per folder:

| Folder | Status | Content |
| --- | --- | --- |
| `crates/protocol` | exists | Shared types of the fleet-agent contract (port of `protocol/`). A change here is its own small commit. |
| `crates/server` | device side | Fleet server: database layer, device API, background jobs. Login, web interface, external API, MCP and remote access are not ported. |
| `crates/agent` | planned | Host agent. |
| `crates/watchdog` | planned | No dependency at all (not even `fleet-protocol`), no network, stays small (CLAUDE.md principle 6). |
| `crates/leds` | planned | Status LEDs. |
| `crates/restore-mover` | planned | Restore mover. |

The planned crates are plans; they do not exist yet. `thermoctl` and fleet share no crate
across repositories: the shared part is fixtures.

## Conformance with the Python contract

`fixtures/protocol/*.json` is produced by running the real pydantic models
(`tools/rust_protocol_fixtures.py --write`, never edited by hand). A pytest test runs
`--check`, so a Python change that drifts turns red; `crates/protocol/tests/conformance.rs`
runs every case. Deliberate difference: certificate pinning is being removed, so
`AgentRegistrationFile` ignores the two fingerprint fields and never writes them.
Known difference: a grant time that falls after the year 9999 once converted to UTC is
rejected here and accepted by Python.

Both deserializing and serializing validate. Parse errors name the type but never quote
the input, and `Debug` leaves out secrets, shell output and log lines
(`crates/protocol/tests/safety.rs`).

## Checks

    cargo fmt --check
    cargo clippy --locked --all-targets -- -D warnings
    cargo test --locked

## Fleet server (`crates/server`)

It runs on the schema the Alembic migrations create, creates and migrates nothing, and refuses
to start on a revision it does not know (`SCHEMA_REVISION` in `src/db/mod.rs`). The environment
variables are the Python service's. A new migration needs, in this crate:
`python crates/server/tools/schema.py --write` (from the repository root) and the new revision.

    fleet-server [--host ADDRESS] [--port PORT]
    fleet-server run-once JOB [--now 'YYYY-MM-DD HH:MM:SS']

Comparison with the Python server, from the repository root:

    FLEET_RUST_SERVER_BIN=$PWD/rust/target/debug/fleet-server \
        python -m pytest --no-cov rust/crates/server/tests/parity

The existing Python HTTP tests can also be answered by the Rust server, run by hand (not in CI):

    FLEET_RUST_SERVER_BIN=$PWD/rust/target/debug/fleet-server \
        PYTHONPATH=$PWD/rust/crates/server/tests/parity \
        python -m pytest -p forward --no-cov tests/test_fleet.py

Tests that patch Python internals or send headers httpx refuses fail there.
`FLEET_TEST_DATABASE_URL` selects MariaDB or PostgreSQL for both kinds of test.
