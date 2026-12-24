use fleet_protocol::{Command, CommandResult, CommandType};

use super::Store;
use crate::crypto;
use crate::db::{Backend, DbError, Result, args};
use crate::time::Micros;

/// The largest sequence the 32-bit id column holds; larger or non-positive
/// resume points are treated as none.
const MAX_SEQUENCE: i64 = i32::MAX as i64;
const EPOCH_ROW_ID: i64 = 1;

pub struct PendingCommand {
    pub sequence: i64,
    pub command: Command,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CommandResultOutcome {
    NotFound,
    Stored,
    DuplicateIdentical,
    Conflict,
}

fn new_epoch() -> Result<String> {
    let bytes = crypto::random_bytes::<16>().map_err(|_| DbError::other("no randomness"))?;
    Ok(crypto::hex(&bytes))
}

impl Store {
    /// Unexpired commands without a result after `after`, oldest first, and
    /// marks them delivered. `after` counts only if it is exactly one of this
    /// apartment's own sequences.
    pub async fn pending_commands(
        &self,
        apartment: &str,
        after: i64,
        now: Micros,
    ) -> Result<Vec<PendingCommand>> {
        // Reading first keeps the idle poll of an open stream free of a write
        // lock.
        let after = match after {
            1..=MAX_SEQUENCE => {
                let own = self
                    .database()
                    .fetch_optional(
                        "SELECT id FROM commands WHERE apartment_id = ? AND id = ?",
                        &args![apartment, after],
                    )
                    .await?;
                if own.is_some() { after } else { 0 }
            }
            _ => 0,
        };
        let rows = self
            .database()
            .fetch_all(
                "SELECT id, command_id, command_type, expires_at, `lines`, protocol_version, \
                 delivered_at FROM commands WHERE apartment_id = ? AND id > ? AND expires_at > ? \
                 AND result_received_at IS NULL ORDER BY id"
                    .replace('`', self.quote())
                    .as_str(),
                &args![apartment, after, now],
            )
            .await?;
        let mut pending = Vec::with_capacity(rows.len());
        let mut undelivered = Vec::new();
        for row in rows {
            let sequence = row.int(0)?;
            let text = row.text(2)?;
            let command = CommandType::ALL
                .iter()
                .copied()
                .find(|c| c.as_str() == text)
                .ok_or_else(|| DbError::other("unknown command type in the database"))?;
            let lines = row
                .opt_int(4)?
                .map(|v| u16::try_from(v).map_err(|_| DbError::other("lines out of range")))
                .transpose()?;
            pending.push(PendingCommand {
                sequence,
                command: Command {
                    id: row.text(1)?,
                    command,
                    expires_at: row
                        .time(3)?
                        .wire()
                        .ok_or_else(|| DbError::other("expires_at out of range"))?,
                    lines,
                    protocol_version: u64::try_from(row.int(5)?)
                        .map_err(|_| DbError::other("protocol version out of range"))?,
                },
            });
            if row.opt_time(6)?.is_none() {
                undelivered.push(sequence);
            }
        }
        for sequence in undelivered {
            self.database()
                .execute(
                    "UPDATE commands SET delivered_at = ? WHERE id = ? AND delivered_at IS NULL",
                    &args![now, sequence],
                )
                .await?;
        }
        Ok(pending)
    }

    /// The identifier quote: `lines` is a reserved word in MariaDB.
    fn quote(&self) -> &'static str {
        match self.database().backend() {
            Backend::MySql => "`",
            _ => "\"",
        }
    }

    /// The first report stays authoritative; an identical repeat is fine.
    pub async fn record_command_result(
        &self,
        apartment: &str,
        result: &CommandResult,
        now: Micros,
    ) -> Result<CommandResultOutcome> {
        let mut tx = self.database().begin().await?;
        let sql = format!(
            "SELECT id, result_received_at, successful, duration_s, error_text FROM commands \
             WHERE command_id = ? AND apartment_id = ?{}",
            tx.for_update()
        );
        let Some(row) = tx
            .fetch_optional(&sql, &args![&result.id, apartment])
            .await?
        else {
            return Ok(CommandResultOutcome::NotFound);
        };
        if row.opt_time(1)?.is_some() {
            let same = row.opt_boolean(2)? == Some(result.successful)
                && row.opt_float(3)? == Some(result.duration_s)
                && row.opt_text(4)? == result.error_text;
            return Ok(if same {
                CommandResultOutcome::DuplicateIdentical
            } else {
                CommandResultOutcome::Conflict
            });
        }
        tx.execute(
            "UPDATE commands SET successful = ?, duration_s = ?, error_text = ?, \
             result_received_at = ? WHERE id = ?",
            &args![
                result.successful,
                result.duration_s,
                result.error_text.as_deref(),
                now,
                row.int(0)?
            ],
        )
        .await?;
        tx.commit().await?;
        Ok(CommandResultOutcome::Stored)
    }

    async fn stored_epoch(&self) -> Result<Option<String>> {
        self.database()
            .fetch_optional(
                "SELECT epoch FROM fleet_epoch WHERE id = ?",
                &args![EPOCH_ROW_ID],
            )
            .await?
            .map(|row| row.text(0))
            .transpose()
    }

    /// The database epoch that prefixes every SSE event id.
    pub async fn epoch(&self) -> Result<String> {
        if let Some(epoch) = self.stored_epoch().await? {
            return Ok(epoch);
        }
        let inserted = self
            .database()
            .execute(
                "INSERT INTO fleet_epoch (id, epoch, created_at) VALUES (?, ?, ?)",
                &args![EPOCH_ROW_ID, new_epoch()?, Micros::now()],
            )
            .await;
        // Losing the race to a concurrent caller is fine: read the winner's.
        if let Err(error) = inserted
            && !error.is_unique_violation()
        {
            return Err(error);
        }
        self.stored_epoch()
            .await?
            .ok_or_else(|| DbError::other("fleet_epoch row missing after insert"))
    }

    /// A new epoch, so that no agent can resume past a restored command.
    pub async fn rotate_epoch(&self, now: Micros) -> Result<String> {
        let epoch = new_epoch()?;
        let mut tx = self.database().begin().await?;
        let updated = tx
            .execute(
                "UPDATE fleet_epoch SET epoch = ?, created_at = ? WHERE id = ?",
                &args![&epoch, now, EPOCH_ROW_ID],
            )
            .await?;
        if updated == 0 {
            tx.execute(
                "INSERT INTO fleet_epoch (id, epoch, created_at) VALUES (?, ?, ?)",
                &args![EPOCH_ROW_ID, &epoch, now],
            )
            .await?;
        }
        tx.commit().await?;
        Ok(epoch)
    }
}
