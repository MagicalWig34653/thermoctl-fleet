//! The queries of `fleet/storage.py` that the device API and the background
//! jobs need. Same statements, same transaction boundaries.

mod alarms;
mod apartments;
mod commands;
mod desired_state;
mod heartbeats;
mod maintenance;
mod registration;
mod retention;
mod rollouts;
mod ui;
mod uploads;

pub use alarms::{AlarmRow, Raised};
pub use apartments::{Apartment, Assignment};
pub use commands::{CommandResultOutcome, PendingCommand};
pub use desired_state::{DesiredStateRow, OutcomeRow, RevisionRefused};
pub use heartbeats::LatestHeartbeat;
pub use maintenance::{AuditRow, GrantRow, NewAudit, NewGrant, Revocation, TokenRow};
pub use registration::{Registration, RegistrationStatus, ThrottleLimits};
pub use rollouts::{Rollout, RolloutApartment, StartRefused};
pub use ui::{AdminOutcome, Credential, Invitation, NewSession, Session, User, manual_lock_until};
pub use uploads::{BackupSummary, BundleOutcome, ExcerptOutcome, PendingRestoreRow, RestoreFetch};

use std::collections::HashMap;

use crate::db::{Database, Result, Tx, args};
use crate::pyjson::{Json, dumps};
use crate::time::Micros;

#[derive(Clone)]
pub struct Store {
    db: Database,
}

/// One row of `inventory_audit_log`.
pub(crate) struct Audit<'a> {
    pub user: &'a str,
    pub entity_type: &'a str,
    pub entity_id: &'a str,
    pub action: &'a str,
    pub reason: Option<&'a str>,
    pub before: Option<Json>,
    pub after: Option<Json>,
}

/// Writes the audit row inside the transaction of the change it describes.
pub(crate) async fn audit(tx: &mut Tx, entry: Audit<'_>) -> Result<()> {
    tx.execute(
        "INSERT INTO inventory_audit_log (timestamp, ui_username, entity_type, entity_id, \
         action, reason, before_json, after_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        &args![
            Micros::now(),
            entry.user,
            entry.entity_type,
            entry.entity_id,
            entry.action,
            entry.reason,
            entry.before.as_ref().map(dumps),
            entry.after.as_ref().map(dumps),
        ],
    )
    .await?;
    Ok(())
}

/// `n` comma separated `?`.
pub(crate) fn marks(n: usize) -> String {
    vec!["?"; n].join(", ")
}

impl Store {
    pub fn new(db: Database) -> Self {
        Self { db }
    }

    pub fn database(&self) -> &Database {
        &self.db
    }

    /// Stored values of the given server settings; secrets stay encrypted.
    pub async fn fleet_settings(&self, names: &[&str]) -> Result<HashMap<String, String>> {
        if names.is_empty() {
            return Ok(HashMap::new());
        }
        let sql = format!(
            "SELECT name, value FROM fleet_settings WHERE name IN ({})",
            marks(names.len())
        );
        let parameters: Vec<_> = names.iter().map(|&n| n.into()).collect();
        self.db
            .fetch_all(&sql, &parameters)
            .await?
            .iter()
            .map(|row| Ok((row.text(0)?, row.text(1)?)))
            .collect()
    }

    pub async fn has_ui_users(&self) -> Result<bool> {
        Ok(self
            .db
            .fetch_optional("SELECT id FROM ui_users LIMIT 1", &[])
            .await?
            .is_some())
    }
}
