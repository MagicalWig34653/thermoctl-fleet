# Rust port of thermoctl-fleet

Python and Go remain in production; nothing here is deployed or built into an image.

One owner per folder:

| Folder | Status | Content |
| --- | --- | --- |
| `crates/protocol` | exists | Shared types of the fleet-agent contract (port of `protocol/`). A change here is its own small commit. |
| `crates/server` | planned | Fleet server. |
| `crates/agent` | planned | Host agent. |
| `crates/watchdog` | ported | No dependency at all (not even `fleet-protocol`), no network, stays small (CLAUDE.md principle 6). |
| `crates/leds` | ported | Status LEDs. No dependency. |
| `crates/restore-mover` | ported | Restore mover. `rustix` for `openat` on held directory descriptors. |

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

## Conformance with the Go programs

`crates/{watchdog,leds,restore-mover}` port `watchdog/`. Their tests include the Go tests and
the contracts in `fixtures/watchdog/` (see `SOURCE.md` there). `check_go_parity.sh` builds the
Go programs and runs both on the same generated directories, including a SIGKILL before every
file-changing system call of the restore mover (x86_64 Linux, needs Go; not part of CI).

The restore mover reads the manifest more strictly than Go: a lone surrogate escape, nesting
deeper than 128, an out-of-range number in an unknown field and `-0` as a size are malformed.

## Checks

    cargo fmt --check
    cargo clippy --locked --all-targets -- -D warnings
    cargo test --locked
