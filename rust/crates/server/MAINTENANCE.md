# Maintenance access in the Rust server: security note

Port of the server side of `thermoctl-fleet-mcp` (specification section 7). The agent stays the
security boundary (CLAUDE.md principle 5): it checks signature, gateway, expiry, revocation and
class itself. Nothing here is deployed.

## Every way in

| Way in | Mounted | Authorized by | Limits |
|---|---|---|---|
| `GET /v1/maintenance/requests` | `fleet-server` | Device token; only that apartment's queue | Unanswered and unexpired requests only; a call under a revoked grant is held back |
| `event: maintenance` on `GET /v1/commands` | `fleet-server` | Same as the command stream | Once per request and connection |
| `POST /v1/maintenance/results` | `fleet-server` | Device token; only a request of that apartment (else 404) | Closed model, 1 MiB JSON cap, first answer stays; a revocation answered `ok: false` stays open |
| `maintenance::rules` (grant form, revoke, MCP tokens) | **not mounted** | An `Actor` built by login: permission `maintenance.mcp`; grant and token also need a just-confirmed second factor | Grant: fresh second factor, reason, 24 h (shell alone 1 h, probe 1 h), not for retired apartments; token also needs one, 1-90 days |
| `maintenance::mcp` (`POST /mcp/maintenance`) | **not mounted** | Personal `fmcp_` token, then account not locked, then permission; a gateway tool also needs the person's own active grant for that gateway and class | 4 waiting calls per person; request expires after 2 min; command one line, 2000 characters |
| Signer `POST /v1/sign` | own process `fleet-maintenance-signer` | Signer bearer token | Grant starts within 5 min of now, model limits, shell and probe budget per hour (default 4 each), fail closed on an unreadable log |
| Signer `GET /v1/public-key` | signer | nothing (public key) | |
| Signer `keygen` / `serve` | command line | file system | Key file 0600, never overwritten |
| `examples/maintenance_driver` | test only | **none**: takes the person from the request | Binds 127.0.0.1; must never be deployed |

## Review of 2026-12-25 (card EA1A96F3)

Read: every source file of the change, against the Python code of `main`. Four points where the
port was behind `main` (card E94D908D), each fixed with a test in `tests/maintenance_access_end.rs`:
a grant without a fresh second factor; a queued call handed out after its grant was revoked; a
revocation closed although the gateway could not store it; revocation, request and audit written
one by one. `end_access_of_user` was added for account management. No open finding.

Accepted as in Python: the signer reads the body before it checks its token (it binds to
127.0.0.1); the signer client follows the proxy settings of the environment.

There is no per-apartment limit on grants and no rate limit on see/check grants.

## What the integration must supply

`Actor` and `McpAccount` are trusted as given. Login has to set `permissions` from the account's
role, `second_factor_confirmed` only for a code accepted for exactly this action, and check the CSRF
token and session before calling `rules`.
Read the code only after the other checks of the form pass, or a refused form uses it up. The web pages keep the form's HTTP statuses and texts from
`FormRefusal`. MCP inventory tools have to be dispatched before `Mcp::handle`.

## When an account loses its access

Account management removes the MCP tokens and revokes the running grants in the same transaction as
its own change (`store::maintenance::end_access_in`): when an account is removed, when a new account
takes a number (rows left behind), and when an account loses `maintenance.mcp` by a change of its role
or of the role's permissions. The first two are what Python does; the last is stricter (Python only
refuses at the next use, see `docs/entscheidungen.md`). A refused change (last manager) ends nothing.

Open for whoever mounts grant issuing and tokens: `create_grant` and `create_token` do not re-check
the account inside their insert, as in Python. A grant signed while the account is removed or loses
the permission would stay. Lock as account management does (`alembic_version`) and re-check account
and permission in that transaction. Not reachable now, nothing mounts them.

## What is signed and what is not

Signed (Ed25519, key only in the signer): the grant, that is grant id, apartment, classes, person,
reason, start and expiry. Not signed: the request around it (request id, request expiry, tool, log
lines, shell command, output number), revocations (they can only take a right away), results from
the gateway, the signer's audit log and the database, including the maintenance audit.

## Secrets

The server holds the signer's URL and bearer token (environment), never a private key; only
`maintenance/signer.rs` touches one (tested). Device and MCP tokens are stored as SHA-256. Shell
output stays in process memory, is handed over once and is neither stored nor logged; what nobody
collects is dropped when the next output arrives after 2 minutes, as in Python; this needs the single server process the stack runs today.
