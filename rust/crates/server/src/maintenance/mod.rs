//! Maintenance access, `thermoctl-fleet-mcp` (specification section 7): a port
//! of `fleet/maintenance.py`, `fleet/maintenance_mcp.py`, the grant form of
//! `fleet/ui_maintenance.py` and `fleet/maintenance_signer.py`.
//!
//! The server is not the security boundary: the agent checks signature,
//! gateway, expiry, revocation and class itself. No private key is read or held
//! here; only [`signer`], the separate signing service, touches one.

pub mod client;
pub mod device;
pub mod mcp;
pub mod outputs;
mod py;
pub mod rules;
pub mod signer;

/// The permission of `fleet/permissions.py` for every maintenance action.
pub const PERMISSION: &str = "maintenance.mcp";

/// The signed-in person, as far as maintenance access needs them. Login builds
/// it; nothing here checks a password, session or code.
#[derive(Debug, Clone)]
pub struct Actor {
    pub user_id: i64,
    pub username: String,
    pub permissions: Vec<String>,
    /// A fresh second factor was accepted for exactly this action.
    pub second_factor_confirmed: bool,
}

impl Actor {
    pub fn may_maintain(&self) -> bool {
        self.permissions.iter().any(|p| p == PERMISSION)
    }
}
