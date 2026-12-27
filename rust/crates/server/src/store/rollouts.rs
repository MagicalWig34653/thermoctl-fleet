//! What the rollout worker reads and writes.

use fleet_protocol::DesiredState;

use super::desired_state::{RevisionRefused, insert_revision};
use super::{Audit, Store, audit};
use crate::db::{DbError, Result, Tx, args};
use crate::pyjson::Json;
use crate::time::Micros;

pub struct Rollout {
    pub id: String,
    pub service: String,
    pub version: String,
    pub digest: String,
    pub reason: String,
    pub state: String,
    pub stagger_hours: f64,
    pub timeout_hours: f64,
    pub pilot_converged_at: Option<Micros>,
}

pub struct RolloutApartment {
    pub apartment_id: String,
    pub is_pilot: bool,
    pub status: String,
    pub revision: Option<i64>,
    pub started_at: Option<Micros>,
}

/// Why an apartment could not be started; the text is stored as the reason the
/// rollout stopped, as the Python side words it.
pub enum StartRefused {
    /// Another worker already started this step.
    NotQueued,
    Refused(String),
    Db(DbError),
}

impl From<DbError> for StartRefused {
    fn from(error: DbError) -> Self {
        Self::Db(error)
    }
}

/// `repr()` of a Python string, as far as ids need it.
fn quoted(value: &str) -> String {
    format!("'{}'", value.replace('\\', "\\\\").replace('\'', "\\'"))
}

async fn apartment_status(
    tx: &mut Tx,
    rollout_id: &str,
    apartment: &str,
) -> std::result::Result<(i64, String), StartRefused> {
    let sql = format!(
        "SELECT id, status FROM rollout_apartments WHERE rollout_id = ? AND apartment_id = ?{}",
        tx.for_update()
    );
    match tx
        .fetch_optional(&sql, &args![rollout_id, apartment])
        .await?
    {
        Some(row) => Ok((row.int(0)?, row.text(1)?)),
        None => Err(StartRefused::Refused(format!(
            "{} is not part of rollout {}.",
            quoted(apartment),
            quoted(rollout_id)
        ))),
    }
}

/// Stops a running rollout and logs it; a stopped one is left as it is.
async fn stop(tx: &mut Tx, rollout_id: &str, reason: &str) -> Result<()> {
    let stopped = tx
        .execute(
            "UPDATE rollouts SET state = 'stopped', stopped_reason = ? \
             WHERE id = ? AND state = 'running'",
            &args![reason, rollout_id],
        )
        .await?;
    if stopped == 1 {
        audit(
            tx,
            Audit {
                user: "system",
                entity_type: "rollout",
                entity_id: rollout_id,
                action: "stopped",
                reason: Some(reason),
                before: None,
                after: Some(Json::Object(vec![("stopped_reason", reason.into())])),
            },
        )
        .await?;
    }
    Ok(())
}

impl Store {
    pub async fn rollout(&self, id: &str) -> Result<Option<Rollout>> {
        self.database()
            .fetch_optional(
                "SELECT id, service, version, digest, reason, state, stagger_hours, \
                 timeout_hours, pilot_converged_at FROM rollouts WHERE id = ?",
                &args![id],
            )
            .await?
            .map(|row| {
                Ok(Rollout {
                    id: row.text(0)?,
                    service: row.text(1)?,
                    version: row.text(2)?,
                    digest: row.text(3)?,
                    reason: row.text(4)?,
                    state: row.text(5)?,
                    stagger_hours: row.opt_float(6)?.unwrap_or_default(),
                    timeout_hours: row.opt_float(7)?.unwrap_or_default(),
                    pilot_converged_at: row.opt_time(8)?,
                })
            })
            .transpose()
    }

    pub async fn running_rollout_ids(&self) -> Result<Vec<String>> {
        self.database()
            .fetch_all("SELECT id FROM rollouts WHERE state = 'running'", &[])
            .await?
            .iter()
            .map(|row| row.text(0))
            .collect()
    }

    /// The queue in position order.
    pub async fn rollout_apartments(&self, rollout_id: &str) -> Result<Vec<RolloutApartment>> {
        self.database()
            .fetch_all(
                "SELECT apartment_id, is_pilot, status, revision, started_at \
                 FROM rollout_apartments WHERE rollout_id = ? ORDER BY position",
                &args![rollout_id],
            )
            .await?
            .iter()
            .map(|row| {
                Ok(RolloutApartment {
                    apartment_id: row.text(0)?,
                    is_pilot: row.boolean(1)?,
                    status: row.text(2)?,
                    revision: row.opt_int(3)?,
                    started_at: row.opt_time(4)?,
                })
            })
            .collect()
    }

    /// The next desired-state revision and the `in_progress` mark in one
    /// transaction, only for a queued apartment.
    pub async fn start_rollout_apartment(
        &self,
        rollout_id: &str,
        apartment: &str,
        state: DesiredState,
        reason: &str,
        now: Micros,
    ) -> std::result::Result<(), StartRefused> {
        let mut tx = self.database().begin().await?;
        let (row_id, status) = apartment_status(&mut tx, rollout_id, apartment).await?;
        if status != "queued" {
            return Err(StartRefused::NotQueued);
        }
        let revision =
            match insert_revision(&mut tx, apartment, state, "rollout-worker", reason, now).await {
                Ok(revision) => revision,
                Err(RevisionRefused::UnknownApartment(a)) => {
                    return Err(StartRefused::Refused(format!(
                        "Unknown apartment {}.",
                        quoted(&a)
                    )));
                }
                Err(RevisionRefused::Retired(a)) => {
                    return Err(StartRefused::Refused(format!(
                        "Apartment {} is retired.",
                        quoted(&a)
                    )));
                }
                Err(RevisionRefused::Db(error)) => return Err(error.into()),
            };
        tx.execute(
            "UPDATE rollout_apartments SET status = 'in_progress', revision = ?, started_at = ?, \
             converged_at = NULL, last_outcome_reason = NULL WHERE id = ?",
            &args![revision, now, row_id],
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn mark_rollout_apartment_converged(
        &self,
        rollout_id: &str,
        apartment: &str,
        now: Micros,
    ) -> Result<()> {
        self.database()
            .execute(
                "UPDATE rollout_apartments SET status = 'converged', converged_at = ? \
                 WHERE rollout_id = ? AND apartment_id = ?",
                &args![now, rollout_id, apartment],
            )
            .await?;
        Ok(())
    }

    /// Records when the last pilot converged, once.
    pub async fn set_rollout_pilot_converged(&self, rollout_id: &str, now: Micros) -> Result<()> {
        self.database()
            .execute(
                "UPDATE rollouts SET pilot_converged_at = ? WHERE id = ? \
                 AND pilot_converged_at IS NULL",
                &args![now, rollout_id],
            )
            .await?;
        Ok(())
    }

    /// Marks the apartment `failed` or `timed_out` and stops the rollout. An
    /// apartment another server already finished stays as it is.
    pub async fn stop_rollout_at_apartment(
        &self,
        rollout_id: &str,
        apartment: &str,
        status: &str,
        apartment_reason: &str,
        rollout_reason: &str,
    ) -> Result<()> {
        let mut tx = self.database().begin().await?;
        let changed = tx
            .execute(
                "UPDATE rollout_apartments SET status = ?, last_outcome_reason = ? \
                 WHERE rollout_id = ? AND apartment_id = ? AND status <> 'converged'",
                &args![status, apartment_reason, rollout_id, apartment],
            )
            .await?;
        if changed == 0 {
            return tx.commit().await;
        }
        stop(&mut tx, rollout_id, rollout_reason).await?;
        tx.commit().await
    }

    pub async fn complete_rollout(&self, rollout_id: &str) -> Result<()> {
        self.database()
            .execute(
                "UPDATE rollouts SET state = 'completed' WHERE id = ? AND state = 'running'",
                &args![rollout_id],
            )
            .await?;
        Ok(())
    }
}
