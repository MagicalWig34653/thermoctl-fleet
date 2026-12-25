//! Login and permissions: the parts of `fleet/ui_auth.py`,
//! `fleet/totp_crypto.py`, `fleet/permissions.py` and
//! `fleet/webauthn_auth.py` that need no database. Cryptography comes from
//! maintained crates; nothing here implements a primitive.

pub mod email;
pub mod names;
mod passkey_ed25519;
pub mod password;
pub mod permission;
pub mod seal;
pub mod totp;
pub mod webauthn;
