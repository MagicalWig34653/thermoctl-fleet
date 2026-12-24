//! Deletion of old operational data. The audit log is never touched.

use super::Store;
use crate::db::{Result, args};
use crate::time::Micros;

impl Store {
    pub async fn delete_heartbeats_older_than(&self, cutoff: Micros) -> Result<u64> {
        self.database()
            .execute(
                "DELETE FROM heartbeats WHERE received_at < ?",
                &args![cutoff],
            )
            .await
    }

    pub async fn delete_events_older_than(&self, cutoff: Micros) -> Result<u64> {
        self.database()
            .execute("DELETE FROM events WHERE received_at < ?", &args![cutoff])
            .await
    }

    /// Cleared alarms only: an open one is kept however old it is.
    pub async fn delete_alarms_older_than(&self, cutoff: Micros) -> Result<u64> {
        self.database()
            .execute(
                "DELETE FROM alarms WHERE raised_at < ? AND cleared_at IS NOT NULL",
                &args![cutoff],
            )
            .await
    }
}
