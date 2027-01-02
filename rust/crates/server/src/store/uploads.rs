//! Backups, pending restores, log excerpts and diagnostic bundles.

use std::collections::BTreeMap;

use fleet_protocol::{BackupKind, CommandType, LogExcerpt};

use super::{Audit, Store, audit, marks};
use crate::crypto;
use crate::db::{Arg, DbError, Result, Row, args};
use crate::pyjson::{Json, dumps_unicode};
use crate::time::{Micros, naive_utc};

#[derive(Debug, Clone)]
pub struct BackupSummary {
    pub backup_id: String,
    pub kind: String,
    pub created_at: Micros,
    pub size_bytes: i64,
    pub content_hash: String,
}

pub struct PendingRestoreRow {
    pub backup_id: String,
    pub key_block: Vec<u8>,
}

pub type RestoreFetch = Option<PendingRestoreRow>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExcerptOutcome {
    NotFound,
    Stored,
    AlreadyExists,
}

pub enum BundleOutcome {
    NotFound,
    AlreadyExists,
    Stored {
        bundle_id: String,
        created_at: Micros,
    },
}

/// `uuid.uuid4().hex`.
fn new_id() -> Result<String> {
    let mut bytes = crypto::random_bytes::<16>().map_err(|_| DbError::other("no randomness"))?;
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    Ok(crypto::hex(&bytes))
}

const BACKUP_COLUMNS: &str = "backup_id, kind, created_at, size_bytes, content_hash";

fn summary(row: &Row) -> Result<BackupSummary> {
    Ok(BackupSummary {
        backup_id: row.text(0)?,
        kind: row.text(1)?,
        created_at: row.time(2)?,
        size_bytes: row.int(3)?,
        content_hash: row.text(4)?,
    })
}

impl Store {
    pub async fn create_backup_record(
        &self,
        apartment: &str,
        kind: BackupKind,
        size_bytes: i64,
        content_hash: &str,
        storage_path: &str,
        now: Micros,
    ) -> Result<BackupSummary> {
        if self.apartment(apartment).await?.is_none() {
            return Err(DbError::other("unknown apartment"));
        }
        let backup_id = new_id()?;
        self.database()
            .execute(
                "INSERT INTO backups (backup_id, apartment_id, kind, created_at, size_bytes, \
                 content_hash, storage_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
                &args![
                    &backup_id,
                    apartment,
                    kind.as_str(),
                    now,
                    size_bytes,
                    content_hash,
                    storage_path
                ],
            )
            .await?;
        Ok(BackupSummary {
            backup_id,
            kind: kind.as_str().to_owned(),
            created_at: now,
            size_bytes,
            content_hash: content_hash.to_owned(),
        })
    }

    pub async fn backup_storage_path(
        &self,
        apartment: &str,
        backup_id: &str,
    ) -> Result<Option<String>> {
        self.database()
            .fetch_optional(
                "SELECT storage_path FROM backups WHERE apartment_id = ? AND backup_id = ?",
                &args![apartment, backup_id],
            )
            .await?
            .map(|row| row.text(0))
            .transpose()
    }

    pub async fn latest_device_config_backup(
        &self,
        apartment: &str,
    ) -> Result<Option<BackupSummary>> {
        let sql = format!(
            "SELECT {BACKUP_COLUMNS} FROM backups WHERE apartment_id = ? AND kind = ? \
             ORDER BY created_at DESC, id DESC LIMIT 1"
        );
        self.database()
            .fetch_optional(&sql, &args![apartment, BackupKind::DeviceConfig.as_str()])
            .await?
            .map(|row| summary(&row))
            .transpose()
    }

    /// Every backup by `(apartment, kind)`, for retention.
    pub async fn all_backups_grouped(
        &self,
    ) -> Result<BTreeMap<(String, String), Vec<BackupSummary>>> {
        let sql = format!("SELECT {BACKUP_COLUMNS}, apartment_id FROM backups ORDER BY id");
        let mut grouped: BTreeMap<_, Vec<_>> = BTreeMap::new();
        for row in self.database().fetch_all(&sql, &[]).await? {
            let summary = summary(&row)?;
            grouped
                .entry((row.text(5)?, summary.kind.clone()))
                .or_default()
                .push(summary);
        }
        Ok(grouped)
    }

    pub async fn all_external_backups_grouped(
        &self,
    ) -> Result<BTreeMap<i64, Vec<(String, Micros)>>> {
        let mut grouped: BTreeMap<_, Vec<_>> = BTreeMap::new();
        let sql = "SELECT instance_id, backup_id, created_at FROM external_backups ORDER BY id";
        for row in self.database().fetch_all(sql, &[]).await? {
            grouped
                .entry(row.int(0)?)
                .or_default()
                .push((row.text(1)?, row.time(2)?));
        }
        Ok(grouped)
    }

    /// Deletes the rows and returns their storage paths: rows first, then
    /// blobs, so that no row ever points at nothing.
    async fn delete_rows_returning_paths(
        &self,
        table: &str,
        backup_ids: &[String],
    ) -> Result<Vec<String>> {
        if backup_ids.is_empty() {
            return Ok(Vec::new());
        }
        let condition = format!("backup_id IN ({})", marks(backup_ids.len()));
        let parameters: Vec<Arg> = backup_ids.iter().map(Arg::from).collect();
        let mut tx = self.database().begin().await?;
        let paths = tx
            .fetch_all(
                &format!("SELECT storage_path FROM {table} WHERE {condition}"),
                &parameters,
            )
            .await?
            .iter()
            .map(|row| row.text(0))
            .collect::<Result<Vec<_>>>()?;
        tx.execute(
            &format!("DELETE FROM {table} WHERE {condition}"),
            &parameters,
        )
        .await?;
        tx.commit().await?;
        Ok(paths)
    }

    pub async fn delete_backups(&self, backup_ids: &[String]) -> Result<Vec<String>> {
        self.delete_rows_returning_paths("backups", backup_ids)
            .await
    }

    pub async fn delete_external_backups(&self, backup_ids: &[String]) -> Result<Vec<String>> {
        self.delete_rows_returning_paths("external_backups", backup_ids)
            .await
    }

    /// Hands a pending restore out once, to the device it is bound to.
    pub async fn fetch_and_delete_pending_restore(
        &self,
        apartment: &str,
        device_id: &str,
        now: Micros,
    ) -> Result<RestoreFetch> {
        let mut tx = self.database().begin().await?;
        let sql = format!(
            "SELECT id, backup_id, key_block FROM pending_restores WHERE apartment_id = ? \
             AND device_id = ? AND expires_at > ?{}",
            tx.for_update()
        );
        let row = tx
            .fetch_optional(&sql, &args![apartment, device_id, now])
            .await?;
        let Some(row) = row else {
            tx.execute(
                "DELETE FROM pending_restores WHERE apartment_id = ? AND expires_at <= ?",
                &args![apartment, now],
            )
            .await?;
            tx.commit().await?;
            return Ok(None);
        };
        let fetched = PendingRestoreRow {
            backup_id: row.text(1)?,
            key_block: row.bytes(2)?,
        };
        let deleted = tx
            .execute(
                "DELETE FROM pending_restores WHERE id = ?",
                &args![row.text(0)?],
            )
            .await?;
        if deleted != 1 {
            return Ok(None);
        }
        tx.execute(
            "UPDATE restore_statuses SET state = 'running', changed_at = ? \
             WHERE apartment_id = ? AND state = 'waiting'",
            &args![now, apartment],
        )
        .await?;
        audit(
            &mut tx,
            Audit {
                user: "<device>",
                entity_type: "restore",
                entity_id: apartment,
                action: "fetched",
                reason: None,
                before: None,
                after: Some(Json::Object(vec![
                    ("backup_id", fetched.backup_id.as_str().into()),
                    ("device_id", device_id.into()),
                ])),
            },
        )
        .await?;
        tx.commit().await?;
        Ok(Some(fetched))
    }

    /// The device's final report; only a fetched restore takes one.
    /// `failure` is a reason code, never the device's own text.
    pub async fn finish_restore(
        &self,
        apartment: &str,
        failure: Option<&str>,
        now: Micros,
    ) -> Result<()> {
        let state = if failure.is_some() {
            "failed"
        } else {
            "success"
        };
        self.database()
            .execute(
                "UPDATE restore_statuses SET state = ?, reason = ?, changed_at = ? \
                 WHERE apartment_id = ? AND state = 'running'",
                &args![state, failure, now, apartment],
            )
            .await?;
        Ok(())
    }

    pub async fn purge_expired_pending_restores(&self, now: Micros) -> Result<u64> {
        self.database()
            .execute(
                "DELETE FROM pending_restores WHERE expires_at <= ?",
                &args![now],
            )
            .await
    }

    async fn has_command(
        &self,
        apartment: &str,
        command_id: &str,
        kind: CommandType,
    ) -> Result<bool> {
        Ok(self
            .database()
            .fetch_optional(
                "SELECT id FROM commands WHERE command_id = ? AND apartment_id = ? \
                 AND command_type = ?",
                &args![command_id, apartment, kind.as_str()],
            )
            .await?
            .is_some())
    }

    /// One excerpt per `fetch_logs` command of this apartment, stored as sent:
    /// filtering happens on the device.
    pub async fn store_log_excerpt(
        &self,
        apartment: &str,
        excerpt: &LogExcerpt,
        now: Micros,
    ) -> Result<ExcerptOutcome> {
        if !self
            .has_command(apartment, &excerpt.command_id, CommandType::FetchLogs)
            .await?
        {
            return Ok(ExcerptOutcome::NotFound);
        }
        let captured_at = naive_utc(&excerpt.captured_at)
            .ok_or_else(|| DbError::other("captured_at out of range"))?;
        let dropped = i32::try_from(excerpt.dropped_lines)
            .map_err(|_| DbError::other("dropped_lines out of range"))?;
        let lines = Json::Array(excerpt.lines.iter().map(|l| l.as_str().into()).collect());
        let mut tx = self.database().begin().await?;
        let existing = tx
            .fetch_optional(
                "SELECT id FROM command_log_excerpts WHERE command_id = ?",
                &args![&excerpt.command_id],
            )
            .await?;
        if existing.is_some() {
            return Ok(ExcerptOutcome::AlreadyExists);
        }
        tx.execute(
            "INSERT INTO command_log_excerpts (command_id, apartment_id, lines_json, \
             dropped_lines, source, captured_at, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            &args![
                &excerpt.command_id,
                apartment,
                dumps_unicode(&lines),
                i64::from(dropped),
                &excerpt.source,
                captured_at,
                now
            ],
        )
        .await?;
        tx.commit().await?;
        Ok(ExcerptOutcome::Stored)
    }

    pub async fn delete_expired_log_excerpts(&self, cutoff: Micros) -> Result<u64> {
        self.database()
            .execute(
                "DELETE FROM command_log_excerpts WHERE received_at < ?",
                &args![cutoff],
            )
            .await
    }

    pub async fn store_diagnostic_bundle(
        &self,
        apartment: &str,
        command_id: &str,
        size_bytes: i64,
        content_hash: &str,
        storage_path: &str,
        now: Micros,
    ) -> Result<BundleOutcome> {
        if !self
            .has_command(apartment, command_id, CommandType::DiagnosticBundle)
            .await?
        {
            return Ok(BundleOutcome::NotFound);
        }
        let bundle_id = new_id()?;
        let mut tx = self.database().begin().await?;
        let existing = tx
            .fetch_optional(
                "SELECT id FROM diagnostic_bundles WHERE command_id = ?",
                &args![command_id],
            )
            .await?;
        if existing.is_some() {
            return Ok(BundleOutcome::AlreadyExists);
        }
        tx.execute(
            "INSERT INTO diagnostic_bundles (bundle_id, command_id, apartment_id, created_at, \
             size_bytes, content_hash, storage_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
            &args![
                &bundle_id,
                command_id,
                apartment,
                now,
                size_bytes,
                content_hash,
                storage_path
            ],
        )
        .await?;
        tx.commit().await?;
        Ok(BundleOutcome::Stored {
            bundle_id,
            created_at: now,
        })
    }

    pub async fn delete_expired_diagnostic_bundles(&self, cutoff: Micros) -> Result<Vec<String>> {
        let mut tx = self.database().begin().await?;
        let paths = tx
            .fetch_all(
                "SELECT storage_path FROM diagnostic_bundles WHERE created_at < ?",
                &args![cutoff],
            )
            .await?
            .iter()
            .map(|row| row.text(0))
            .collect::<Result<Vec<_>>>()?;
        tx.execute(
            "DELETE FROM diagnostic_bundles WHERE created_at < ?",
            &args![cutoff],
        )
        .await?;
        tx.commit().await?;
        Ok(paths)
    }
}
