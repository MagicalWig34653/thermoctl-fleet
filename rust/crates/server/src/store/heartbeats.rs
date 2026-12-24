use fleet_protocol::heartbeat::StorageMedium;
use fleet_protocol::zigbee_topology::ZigbeeTopology;
use fleet_protocol::{Event, Heartbeat, PROTOCOL_VERSION, fault_kind_from_key};

use super::Store;
use crate::db::{Backend, DbError, Result, Tx, args};
use crate::time::{Micros, naive_utc};

/// How many of the newest rows are searched for one that still validates.
const LATEST_SCAN_LIMIT: i64 = 50;
/// A `sent_at` further ahead of the receipt time comes from a wrong clock and
/// is not folded into the wear history.
const WEAR_MAX_CLOCK_AHEAD_S: u64 = 10 * 60;

pub struct LatestHeartbeat {
    pub heartbeat: Heartbeat,
    pub received_at: Micros,
    pub outdated: bool,
}

/// A stored row that no longer validates is skipped, not an error.
fn parse_stored(payload: &str) -> Option<Heartbeat> {
    match serde_json::from_str(payload) {
        Ok(heartbeat) => Some(heartbeat),
        Err(_) => {
            tracing::warn!("Skipping a stored heartbeat row that no longer validates.");
            None
        }
    }
}

fn instant(heartbeat: &Heartbeat) -> Result<Micros> {
    naive_utc(&heartbeat.sent_at).ok_or_else(|| DbError::other("sent_at is out of range"))
}

/// Bytes written since the previous heartbeat; a smaller counter means the
/// device rebooted.
fn written_delta(previous: Option<i64>, counter: Option<i64>) -> i64 {
    match (previous, counter) {
        (Some(previous), Some(counter)) if counter >= previous => counter - previous,
        (Some(_), Some(counter)) => counter,
        _ => 0,
    }
}

fn medium_text(medium: StorageMedium) -> &'static str {
    medium.as_str()
}

impl Store {
    /// Stores heartbeats in one transaction. A `sent_at` already stored for
    /// the apartment is skipped by the database itself, so concurrent resends
    /// cannot duplicate rows.
    pub async fn save_heartbeats(
        &self,
        apartment: &str,
        heartbeats: &[Heartbeat],
        received_at: Micros,
    ) -> Result<()> {
        let mut tx = self.database().begin().await?;
        let conflict = match tx.backend() {
            Backend::MySql => "ON DUPLICATE KEY UPDATE apartment_id = apartment_id",
            _ => "ON CONFLICT (apartment_id, sent_at) DO NOTHING",
        };
        let sql = format!(
            "INSERT INTO heartbeats (apartment_id, received_at, sent_at, protocol_version, \
             payload_json) VALUES (?, ?, ?, ?, ?) {conflict}"
        );
        for heartbeat in heartbeats {
            let payload = serde_json::to_string(heartbeat)
                .map_err(|_| DbError::other("heartbeat cannot be serialized"))?;
            let version = i64::try_from(heartbeat.protocol_version).unwrap_or(i64::MAX);
            tx.execute(
                &sql,
                &args![
                    apartment,
                    received_at,
                    instant(heartbeat)?,
                    version,
                    payload
                ],
            )
            .await?;
        }
        tx.commit().await?;
        // Wear after the heartbeat is committed: a failure here never loses it.
        if heartbeats.iter().any(|h| h.storage.is_some())
            && let Err(error) = self.record_wear(apartment, heartbeats, received_at).await
        {
            tracing::warn!(%error, "Storing the storage wear values failed; heartbeat kept.");
        }
        Ok(())
    }

    async fn record_wear(
        &self,
        apartment: &str,
        heartbeats: &[Heartbeat],
        received_at: Micros,
    ) -> Result<()> {
        let limit = received_at.plus(std::time::Duration::from_secs(WEAR_MAX_CLOCK_AHEAD_S));
        let mut reports = Vec::new();
        for heartbeat in heartbeats {
            let sent_at = instant(heartbeat)?;
            if heartbeat.storage.is_some() && sent_at <= limit {
                reports.push((sent_at, heartbeat));
            }
        }
        reports.sort_by_key(|(sent_at, _)| *sent_at);
        if reports.is_empty() {
            return Ok(());
        }
        let mut tx = self.database().begin().await?;
        apply_wear(&mut tx, apartment, &reports).await?;
        tx.commit().await
    }

    /// The most recently received readable heartbeat.
    pub async fn latest_heartbeat(&self, apartment: &str) -> Result<Option<LatestHeartbeat>> {
        let rows = self
            .database()
            .fetch_all(
                "SELECT payload_json, received_at, protocol_version FROM heartbeats \
                 WHERE apartment_id = ? ORDER BY received_at DESC, sent_at DESC, id DESC LIMIT ?",
                &args![apartment, LATEST_SCAN_LIMIT],
            )
            .await?;
        for row in rows {
            if let Some(heartbeat) = parse_stored(&row.text(0)?) {
                return Ok(Some(LatestHeartbeat {
                    heartbeat,
                    received_at: row.time(1)?,
                    outdated: row.int(2)? < i64::try_from(PROTOCOL_VERSION).unwrap_or(i64::MAX),
                }));
            }
        }
        Ok(None)
    }

    /// Receipt time of the newest row, readable or not.
    pub async fn latest_received_at(&self, apartment: &str) -> Result<Option<Micros>> {
        let row = self
            .database()
            .fetch_optional(
                "SELECT received_at FROM heartbeats WHERE apartment_id = ? \
                 ORDER BY received_at DESC LIMIT 1",
                &args![apartment],
            )
            .await?;
        row.map(|row| row.time(0)).transpose()
    }

    /// `(received_at, worst signal quality)` after `since`, newest first.
    pub async fn signal_readings(
        &self,
        apartment: &str,
        since: Micros,
    ) -> Result<Vec<(Micros, u8)>> {
        let rows = self
            .database()
            .fetch_all(
                "SELECT received_at, payload_json FROM heartbeats WHERE apartment_id = ? \
                 AND received_at > ? ORDER BY received_at DESC",
                &args![apartment, since],
            )
            .await?;
        let mut readings = Vec::new();
        for row in rows {
            let worst = parse_stored(&row.text(1)?)
                .and_then(|h| h.devices)
                .and_then(|d| d.worst_signal_quality);
            if let Some(worst) = worst {
                readings.push((row.time(0)?, worst));
            }
        }
        Ok(readings)
    }

    /// Keeps only the derived fault kind: `titel` and `text` carry tenant data.
    pub async fn save_event(
        &self,
        apartment: &str,
        event: &Event,
        received_at: Micros,
    ) -> Result<()> {
        let kind = fault_kind_from_key(&event.schluessel).map(|k| k.as_str());
        self.database()
            .execute(
                "INSERT INTO events (apartment_id, schluessel, schwere, fault_kind, received_at) \
                 VALUES (?, ?, ?, ?, ?)",
                &args![
                    apartment,
                    &event.schluessel,
                    &event.schwere,
                    kind,
                    received_at
                ],
            )
            .await?;
        Ok(())
    }

    /// Keeps the newest report only, also when delivery is reordered.
    pub async fn save_zigbee_topology(
        &self,
        apartment: &str,
        topology: &ZigbeeTopology,
    ) -> Result<()> {
        let taken_at = naive_utc(&topology.taken_at)
            .ok_or_else(|| DbError::other("taken_at is out of range"))?;
        let payload = serde_json::to_string(topology)
            .map_err(|_| DbError::other("topology cannot be serialized"))?;
        self.database()
            .execute(
                "UPDATE apartments SET zigbee_topology_at = ?, zigbee_topology_json = ? \
                 WHERE id = ? AND token_hash IS NOT NULL \
                 AND (zigbee_topology_at IS NULL OR zigbee_topology_at < ?)",
                &args![taken_at, payload, apartment, taken_at],
            )
            .await?;
        Ok(())
    }
}

struct WearRow {
    id: Option<i64>,
    day: jiff::civil::Date,
    written_bytes: i64,
    last_counter: Option<i64>,
    last_sent_at: Micros,
}

/// Folds reports (oldest first) into one row per apartment and Berlin day. A
/// report not newer than the last one applied is skipped.
async fn apply_wear(tx: &mut Tx, apartment: &str, reports: &[(Micros, &Heartbeat)]) -> Result<()> {
    let sql = format!(
        "SELECT id, day, written_bytes, last_counter, last_sent_at FROM storage_wear_days \
         WHERE apartment_id = ? ORDER BY day DESC LIMIT 1{}",
        tx.for_update()
    );
    let mut latest = tx
        .fetch_optional(&sql, &args![apartment])
        .await?
        .map(|row| {
            Ok::<_, DbError>(WearRow {
                id: Some(row.int(0)?),
                day: row.date(1)?,
                written_bytes: row.int(2)?,
                last_counter: row.opt_int(3)?,
                last_sent_at: row.time(4)?,
            })
        })
        .transpose()?;
    for &(sent_at, heartbeat) in reports {
        let Some(report) = &heartbeat.storage else {
            continue;
        };
        if latest.as_ref().is_some_and(|l| sent_at <= l.last_sent_at) {
            continue;
        }
        let counter = report
            .written_bytes_since_boot
            .map(|v| i64::try_from(v).unwrap_or(i64::MAX));
        let delta = written_delta(latest.as_ref().and_then(|l| l.last_counter), counter);
        let day = sent_at
            .berlin_date()
            .ok_or_else(|| DbError::other("sent_at is out of range"))?;
        let previous = latest.filter(|l| l.day == day);
        let written = previous
            .as_ref()
            .map_or(0, |l| l.written_bytes)
            .saturating_add(delta);
        let values = [
            medium_text(report.medium).into(),
            report.life_time_a.map(i64::from).into(),
            report.life_time_b.map(i64::from).into(),
            report.pre_eol.map(i64::from).into(),
            report
                .fs_errors
                .map(|v| i64::try_from(v).unwrap_or(i64::MAX))
                .into(),
            written.into(),
            counter.into(),
            crate::db::Arg::from(sent_at),
        ];
        let mut parameters = values.to_vec();
        let id = previous.and_then(|l| l.id);
        match id {
            Some(id) => {
                parameters.push(id.into());
                tx.execute(
                    "UPDATE storage_wear_days SET medium = ?, life_time_a = ?, life_time_b = ?, \
                     pre_eol = ?, fs_errors = ?, written_bytes = ?, last_counter = ?, \
                     last_sent_at = ? WHERE id = ?",
                    &parameters,
                )
                .await?;
            }
            None => {
                parameters.push(apartment.into());
                parameters.push(day.into());
                tx.execute(
                    "INSERT INTO storage_wear_days (medium, life_time_a, life_time_b, pre_eol, \
                     fs_errors, written_bytes, last_counter, last_sent_at, apartment_id, day) \
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    &parameters,
                )
                .await?;
            }
        }
        // The id of a fresh row is needed only if a later report has its day.
        let id = match id {
            Some(id) => Some(id),
            None => Some(
                tx.fetch_optional(
                    "SELECT id FROM storage_wear_days WHERE apartment_id = ? AND day = ?",
                    &args![apartment, day],
                )
                .await?
                .ok_or_else(|| DbError::other("wear row vanished"))?
                .int(0)?,
            ),
        };
        latest = Some(WearRow {
            id,
            day,
            written_bytes: written,
            last_counter: counter,
            last_sent_at: sent_at,
        });
    }
    Ok(())
}
