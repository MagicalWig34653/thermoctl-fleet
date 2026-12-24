# Maintenance access in the Rust server: security note

Port of the server side of `thermoctl-fleet-mcp` (specification section 7). The agent stays the
security boundary (CLAUDE.md principle 5): it checks signature, gateway, expiry, revocation and
class itself. Nothing here is deployed.

## Every way in

| Way in | Mounted | Authorized by | Limits |
|---|---|---|---|
| `GET /v1/maintenance/requests` | `fleet-server` | Device token; only that apartment's queue | Unanswered and unexpired requests only |
| `event: maintenance` on `GET /v1/commands` | `fleet-server` | Same as the command stream | Once per request and connection |
| `POST /v1/maintenance/results` | `fleet-server` | Device token; only a request of that apartment (else 404) | Closed model, 16 MiB JSON cap, first answer stays |
| `maintenance::rules` (grant form, revoke, MCP tokens) | **not mounted** | An `Actor` built by login: permission `maintenance.mcp`; a token also needs a just-confirmed second factor | Grant: reason, 24 h (shell alone 1 h, probe 1 h), not for retired apartments; token 1-90 days |
| `maintenance::mcp` (`POST /mcp/maintenance`) | **not mounted** | Personal `fmcp_` token, then account not locked, then permission; a gateway tool also needs the person's own active grant for that gateway and class | 4 waiting calls per person; request expires after 2 min; command one line, 2000 characters |
| Signer `POST /v1/sign` | own process `fleet-maintenance-signer` | Signer bearer token | Grant starts within 5 min of now, model limits, shell and probe budget per hour (default 4 each), fail closed on an unreadable log |
| Signer `GET /v1/public-key` | signer | nothing (public key) | |
| Signer `keygen` / `serve` | command line | file system | Key file 0600, never overwritten |
| `examples/maintenance_driver` | test only | **none**: takes the person from the request | Binds 127.0.0.1; must never be deployed |

There is no per-apartment limit on grants and no rate limit on see/check grants.

## What the integration must supply

`Actor` and `McpAccount` are trusted as given. Login has to set `permissions` from the account's
role, `second_factor_confirmed` only for a code accepted for exactly this action, and check the CSRF
token and session before calling `rules`. The web pages keep the form's HTTP statuses and texts from
`FormRefusal`. MCP inventory tools have to be dispatched before `Mcp::handle`.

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
