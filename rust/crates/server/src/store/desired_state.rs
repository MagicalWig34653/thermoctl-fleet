use fleet_protocol::{DesiredState, DesiredStateOutcomeReport};

use super::{Audit, Store, audit};
use crate::db::{DbError, Result, Tx, args};
use crate::pyjson::Json;
use crate::time::Micros;

pub struct DesiredStateRow {
    pub revision: i64,
    pub state_json: String,
}

pub struct OutcomeRow {
    pub revision: i64,
    pub successful: bool,
    pub reason: String,
    pub reported_at: Micros,
}

/// Why a new revision was not written.
pub enum RevisionRefused {
    UnknownApartment(String),
    Retired(String),
    Db(DbError),
}

impl From<DbError> for RevisionRefused {
    fn from(error: DbError) -> Self {
        Self::Db(error)
    }
}

impl Store {
    pub async fn desired_state(&self, apartment: &str) -> Result<Option<DesiredStateRow>> {
        self.database()
            .fetch_optional(
                "SELECT revision, state_json FROM desired_states WHERE apartment_id = ? \
                 ORDER BY revision DESC LIMIT 1",
                &args![apartment],
            )
            .await?
            .map(|row| {
                Ok(DesiredStateRow {
                    revision: row.int(0)?,
                    state_json: row.text(1)?,
                })
            })
            .transpose()
    }

    /// Appends one report of the agent.
    pub async fn record_desired_state_outcome(
        &self,
        apartment: &str,
        report: &DesiredStateOutcomeReport,
        now: Micros,
    ) -> Result<()> {
        // Larger revisions than the column holds cannot name a stored one.
        let revision =
            i32::try_from(report.revision).map_err(|_| DbError::other("revision out of range"))?;
        self.database()
            .execute(
                "INSERT INTO desired_state_outcomes (apartment_id, revision, successful, reason, \
                 service, reported_at) VALUES (?, ?, ?, ?, ?, ?)",
                &args![
                    apartment,
                    i64::from(revision),
                    report.successful,
                    &report.reason,
                    report.service.as_deref(),
                    now
                ],
            )
            .await?;
        Ok(())
    }

    pub async fn latest_desired_state_outcome(
        &self,
        apartment: &str,
    ) -> Result<Option<OutcomeRow>> {
        self.database()
            .fetch_optional(
                "SELECT revision, successful, reason, reported_at FROM desired_state_outcomes \
                 WHERE apartment_id = ? ORDER BY id DESC LIMIT 1",
                &args![apartment],
            )
            .await?
            .map(|row| {
                Ok(OutcomeRow {
                    revision: row.int(0)?,
                    successful: row.boolean(1)?,
                    reason: row.text(2)?,
                    reported_at: row.time(3)?,
                })
            })
            .transpose()
    }
}

/// Inserts the next revision and its audit row inside the caller's write
/// transaction. The apartment row is locked first, so two writers cannot
/// pick the same number.
pub(super) async fn insert_revision(
    tx: &mut Tx,
    apartment: &str,
    mut state: DesiredState,
    user: &str,
    reason: &str,
    now: Micros,
) -> std::result::Result<i64, RevisionRefused> {
    let sql = format!(
        "SELECT state FROM apartments WHERE id = ?{}",
        tx.for_update()
    );
    let Some(row) = tx.fetch_optional(&sql, &args![apartment]).await? else {
        return Err(RevisionRefused::UnknownApartment(apartment.to_owned()));
    };
    if row.text(0)? == "retired" {
        return Err(RevisionRefused::Retired(apartment.to_owned()));
    }
    // A locking read on MariaDB, so it sees what a concurrent writer committed.
    let latest_sql = format!(
        "SELECT revision FROM desired_states WHERE apartment_id = ? \
         ORDER BY revision DESC LIMIT 1{}",
        tx.for_update()
    );
    let latest = match tx.fetch_optional(&latest_sql, &args![apartment]).await? {
        Some(row) => row.int(0)?,
        None => 0,
    };
    let revision = latest + 1;
    state.revision = u64::try_from(revision).map_err(|_| DbError::other("negative revision"))?;
    let state_json = serde_json::to_string(&state)
        .map_err(|_| DbError::other("desired state cannot be serialized"))?;
    tx.execute(
        "INSERT INTO desired_states (apartment_id, revision, state_json, created_at, created_by, \
         reason) VALUES (?, ?, ?, ?, ?, ?)",
        &args![apartment, revision, state_json, now, user, reason],
    )
    .await?;

    let services = &state.services;
    let digests = [
        ("thermoctl", &services.thermoctl),
        ("zigbee2mqtt", &services.zigbee2mqtt),
        ("mosquitto", &services.mosquitto),
        ("agent", &services.agent),
    ]
    .into_iter()
    .map(|(name, s)| (name, Json::Str(s.digest.clone())))
    .collect();
    let window = Json::Object(vec![
        ("from_", Json::Str(state.window.from_.to_string())),
        ("until", Json::Str(state.window.until.to_string())),
        (
            "not_below_outdoor_temp_c",
            Json::Float(state.window.not_below_outdoor_temp_c),
        ),
    ]);
    let external = state.z2m_external.as_ref().map_or(Json::Null, |z| {
        Json::Object(vec![
            ("host", Json::Str(z.host.clone())),
            ("port", Json::Int(z.port.into())),
            ("tls", Json::Bool(z.tls)),
            ("base_topic", Json::Str(z.base_topic.clone())),
            (
                "device_count",
                Json::Int(i64::try_from(z.devices.len()).unwrap_or(i64::MAX)),
            ),
            ("allow_switching", Json::Bool(z.allow_switching)),
        ])
    });
    audit(
        tx,
        Audit {
            user,
            entity_type: "desired_state",
            entity_id: apartment,
            action: "revision_created",
            reason: Some(reason),
            before: None,
            after: Some(Json::Object(vec![
                ("revision", Json::Int(revision)),
                ("digests", Json::Object(digests)),
                ("window", window),
                ("z2m_external", external),
            ])),
        },
    )
    .await?;
    Ok(revision)
}
