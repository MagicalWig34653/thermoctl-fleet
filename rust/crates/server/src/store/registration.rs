//! Device registration, token issue and token rotation, and their throttle.

use std::time::Duration;

use super::{Audit, Store, audit};
use crate::crypto::{self, hash_token};
use crate::db::{Arg, Backend, DbError, Result, args};
use crate::pyjson::Json;
use crate::time::Micros;

const TOKEN_NONCE_VALID: Duration = Duration::from_secs(5 * 60);

pub struct Registration {
    pub id: i64,
    pub device_id: String,
    pub apartment_id: Option<String>,
    pub public_key: Option<String>,
    pub confirmed: bool,
    pub invalidated: bool,
    pub token_issued: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RegistrationStatus {
    Confirmed,
    Pending,
}

#[derive(Debug, Clone, Copy)]
pub struct ThrottleLimits {
    pub threshold: i64,
    pub window: Duration,
    pub duration: Duration,
}

fn new_token(apartment: &str) -> Result<String> {
    let random = crypto::token_urlsafe::<32>().map_err(|_| DbError::other("no randomness"))?;
    Ok(format!("agent_{apartment}_{random}"))
}

impl Store {
    /// Reserves one attempt for `(ip, purpose)` before anything is looked up;
    /// `false` when over the limit. One statement decides, so concurrent
    /// requests cannot overrun the limit.
    pub async fn reserve_registration_throttle(
        &self,
        ip: &str,
        purpose: &str,
        now: Micros,
        limits: ThrottleLimits,
    ) -> Result<bool> {
        let key = [("ip", ip), ("purpose", purpose)];
        self.reserve_throttle("device_registration_throttle", &key, now, limits)
            .await
    }

    /// The login's throttle, by address or by another key in its place.
    pub async fn reserve_login_attempt(
        &self,
        ip: &str,
        now: Micros,
        limits: ThrottleLimits,
    ) -> Result<bool> {
        self.reserve_throttle("ui_login_throttle", &[("ip", ip)], now, limits)
            .await
    }

    pub async fn release_login_attempt(&self, ip: &str) -> Result<()> {
        self.release_throttle("ui_login_throttle", &[("ip", ip)])
            .await
    }

    /// Counts an attempt before it is checked, in one statement, so that
    /// concurrent ones cannot pass together.
    async fn reserve_throttle(
        &self,
        table: &str,
        key: &[(&str, &str)],
        now: Micros,
        limits: ThrottleLimits,
    ) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        let columns: Vec<&str> = key.iter().map(|(column, _)| *column).collect();
        let columns = columns.join(", ");
        let marks = super::marks(key.len());
        let first = key.first().map_or("ip", |(column, _)| *column);
        let conflict = match tx.backend() {
            Backend::MySql => format!("ON DUPLICATE KEY UPDATE {first} = {first}"),
            _ => format!("ON CONFLICT ({columns}) DO NOTHING"),
        };
        let condition: Vec<String> = key.iter().map(|(c, _)| format!("{c} = ?")).collect();
        let condition = condition.join(" AND ");
        let values: Vec<Arg> = key.iter().map(|&(_, value)| value.into()).collect();
        let mut args = values.clone();
        args.push(now.into());
        tx.execute(
            &format!(
                "INSERT INTO {table} ({columns}, failures, window_started_at, blocked_until) \
                 VALUES ({marks}, 0, ?, NULL) {conflict}"
            ),
            &args,
        )
        .await?;
        let deadline = now.minus(limits.window);
        let blocked_until = now.plus(limits.duration);
        // With a threshold below one, the first attempt of a window blocks.
        let fresh_block = (limits.threshold < 1).then_some(blocked_until);
        // `failures` is assigned last: MariaDB runs with
        // SIMULTANEOUS_ASSIGNMENT, the others read the old row anyway.
        tx.execute(
            &format!(
                "UPDATE {table} SET \
             blocked_until = CASE \
               WHEN blocked_until IS NOT NULL AND blocked_until > ? THEN blocked_until \
               WHEN window_started_at < ? THEN ? \
               WHEN failures + 1 > ? THEN ? \
               ELSE blocked_until END, \
             window_started_at = CASE \
               WHEN blocked_until IS NOT NULL AND blocked_until > ? THEN window_started_at \
               WHEN window_started_at < ? THEN ? \
               ELSE window_started_at END, \
             failures = CASE \
               WHEN blocked_until IS NOT NULL AND blocked_until > ? THEN failures \
               WHEN window_started_at < ? THEN 1 \
               ELSE failures + 1 END \
             WHERE {condition}"
            ),
            &[
                args![
                    now,
                    deadline,
                    fresh_block,
                    limits.threshold,
                    blocked_until,
                    now,
                    deadline,
                    now,
                    now,
                    deadline,
                ]
                .to_vec(),
                values.clone(),
            ]
            .concat(),
        )
        .await?;
        let row = tx
            .fetch_optional(
                &format!(
                    "SELECT failures, \
                     CASE WHEN blocked_until > ? THEN 1 ELSE 0 END \
                     FROM {table} WHERE {condition}"
                ),
                &[vec![now.into()], values.clone()].concat(),
            )
            .await?;
        // The count alone is not enough: a success given back while the block
        // runs lowers it below the threshold again.
        let within = match row {
            Some(row) => row.int(1)? == 0 && row.int(0)? <= limits.threshold,
            None => true,
        };
        tx.commit().await?;
        Ok(within)
    }

    pub async fn release_registration_throttle(&self, ip: &str, purpose: &str) -> Result<()> {
        let key = [("ip", ip), ("purpose", purpose)];
        self.release_throttle("device_registration_throttle", &key)
            .await
    }

    /// Gives a legitimate request's reservation back.
    async fn release_throttle(&self, table: &str, key: &[(&str, &str)]) -> Result<()> {
        let condition: Vec<String> = key.iter().map(|(c, _)| format!("{c} = ?")).collect();
        let values: Vec<Arg> = key.iter().map(|&(_, value)| value.into()).collect();
        self.database()
            .execute(
                &format!(
                    "UPDATE {table} SET failures = \
                     CASE WHEN failures > 0 THEN failures - 1 ELSE 0 END WHERE {}",
                    condition.join(" AND ")
                ),
                &values,
            )
            .await?;
        Ok(())
    }

    /// Consumes a registration code once. `false` for every refusal alike.
    pub async fn record_device_report(
        &self,
        registration_code: &str,
        public_key: &str,
        verification_code: &str,
        now: Micros,
    ) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        let sql = format!(
            "SELECT r.id, r.device_id FROM device_registrations r WHERE r.code_hash = ? \
             AND r.used_at IS NULL AND r.invalidated_at IS NULL AND r.confirmed_at IS NULL \
             AND r.expires_at > ? AND NOT EXISTS (SELECT 1 FROM devices d \
             WHERE d.id = r.device_id AND d.state = 'decommissioned'){}",
            tx.for_update()
        );
        let Some(row) = tx
            .fetch_optional(&sql, &args![hash_token(registration_code), now])
            .await?
        else {
            return Ok(false);
        };
        let (id, device_id) = (row.int(0)?, row.text(1)?);
        let updated = tx
            .execute(
                "UPDATE device_registrations SET used_at = ?, public_key = ?, \
                 verification_code = ?, reported_at = ? WHERE id = ? AND used_at IS NULL",
                &args![now, public_key, verification_code, now, id],
            )
            .await?;
        if updated != 1 {
            return Ok(false);
        }
        tx.execute(
            "UPDATE devices SET state = 'reported' WHERE id = ?",
            &args![device_id],
        )
        .await?;
        tx.commit().await?;
        Ok(true)
    }

    pub async fn device_for_registration_code(&self, code: &str) -> Result<Option<String>> {
        self.database()
            .fetch_optional(
                "SELECT device_id FROM device_registrations WHERE code_hash = ? \
                 ORDER BY id DESC LIMIT 1",
                &args![hash_token(code)],
            )
            .await?
            .map(|row| row.text(0))
            .transpose()
    }

    /// The device-facing id of the active registration; assigned once, a
    /// retry gets the same one.
    pub async fn assign_registration_external_id(&self, device_id: &str) -> Result<Option<String>> {
        let candidate =
            crypto::token_urlsafe::<24>().map_err(|_| DbError::other("no randomness"))?;
        let mut tx = self.database().begin().await?;
        let sql = format!(
            "SELECT id, external_id FROM device_registrations WHERE device_id = ? \
             AND invalidated_at IS NULL AND confirmed_at IS NULL{}",
            tx.for_update()
        );
        let Some(row) = tx.fetch_optional(&sql, &args![device_id]).await? else {
            return Ok(None);
        };
        if let Some(existing) = row.opt_text(1)? {
            return Ok(Some(existing));
        }
        tx.execute(
            "UPDATE device_registrations SET external_id = ? WHERE id = ? AND external_id IS NULL",
            &args![&candidate, row.int(0)?],
        )
        .await?;
        tx.commit().await?;
        Ok(Some(candidate))
    }

    pub async fn registration(&self, external_id: &str) -> Result<Option<Registration>> {
        self.database()
            .fetch_optional(
                "SELECT id, device_id, apartment_id, public_key, confirmed_at, invalidated_at, \
                 token_issued_at FROM device_registrations WHERE external_id = ?",
                &args![external_id],
            )
            .await?
            .map(|row| {
                Ok(Registration {
                    id: row.int(0)?,
                    device_id: row.text(1)?,
                    apartment_id: row.opt_text(2)?,
                    public_key: row.opt_text(3)?,
                    confirmed: row.opt_time(4)?.is_some(),
                    invalidated: row.opt_time(5)?.is_some(),
                    token_issued: row.opt_time(6)?.is_some(),
                })
            })
            .transpose()
    }

    /// `None`: unknown, invalidated or already holding its token.
    pub async fn registration_status(
        &self,
        external_id: &str,
    ) -> Result<Option<RegistrationStatus>> {
        Ok(match self.registration(external_id).await? {
            Some(r) if !r.invalidated && !r.token_issued => Some(if r.confirmed {
                RegistrationStatus::Confirmed
            } else {
                RegistrationStatus::Pending
            }),
            _ => None,
        })
    }

    /// Stores a fresh nonce for a confirmed registration and returns its
    /// expiry. An earlier nonce stops working.
    pub async fn issue_token_challenge(
        &self,
        external_id: &str,
        nonce_hash: &str,
        now: Micros,
    ) -> Result<Option<Micros>> {
        let expires = now.plus(TOKEN_NONCE_VALID);
        let updated = self
            .database()
            .execute(
                "UPDATE device_registrations SET token_nonce_hash = ?, \
                 token_nonce_expires_at = ?, token_nonce_consumed_at = NULL \
                 WHERE external_id = ? AND invalidated_at IS NULL AND confirmed_at IS NOT NULL \
                 AND token_issued_at IS NULL",
                &args![nonce_hash, expires, external_id],
            )
            .await?;
        Ok((updated > 0).then_some(expires))
    }

    /// Issues the apartment token for a registration whose signature the
    /// caller has verified. Nonce, assignment and apartment are checked by
    /// the same statement that marks the token issued: exactly one wins.
    pub async fn issue_device_token(
        &self,
        external_id: &str,
        nonce: &str,
        now: Micros,
    ) -> Result<Option<String>> {
        let Some(registration) = self.registration(external_id).await? else {
            return Ok(None);
        };
        let Some(apartment) = registration.apartment_id else {
            return Ok(None);
        };
        let token = new_token(&apartment)?;
        let mut tx = self.database().begin().await?;
        // Lock order as the writers of assignments and apartments use it.
        let updated = tx
            .execute(
                "UPDATE device_registrations SET token_issued_at = ?, token_nonce_consumed_at = ? \
                 WHERE id = ? AND confirmed_at IS NOT NULL AND invalidated_at IS NULL \
                 AND token_issued_at IS NULL AND token_nonce_hash = ? \
                 AND token_nonce_consumed_at IS NULL AND token_nonce_expires_at IS NOT NULL \
                 AND token_nonce_expires_at > ? \
                 AND EXISTS (SELECT 1 FROM assignments WHERE device_id = ? AND apartment_id = ? \
                 AND ended_at IS NULL) \
                 AND EXISTS (SELECT 1 FROM apartments WHERE id = ? AND state <> 'retired')",
                &args![
                    now,
                    now,
                    registration.id,
                    hash_token(nonce),
                    now,
                    &registration.device_id,
                    &apartment,
                    &apartment
                ],
            )
            .await?;
        if updated != 1 {
            return Ok(None);
        }
        let stored = tx
            .execute(
                "UPDATE apartments SET token_hash = ?, reauth_old_token_hash = NULL, \
                 rotation_nonce_hash = NULL, rotation_nonce_expires_at = NULL, \
                 rotation_nonce_consumed_at = NULL WHERE id = ? AND state <> 'retired'",
                &args![hash_token(&token), &apartment],
            )
            .await?;
        if stored != 1 {
            return Err(DbError::other("apartment changed during token issue"));
        }
        audit(
            &mut tx,
            Audit {
                user: "agent:registration",
                entity_type: "device",
                entity_id: &registration.device_id,
                action: "token_issued",
                reason: None,
                before: Some(Json::Object(vec![("token_issued_at", Json::Null)])),
                after: Some(Json::Object(vec![(
                    "token_issued_at",
                    Json::Str(now.isoformat_naive()),
                )])),
            },
        )
        .await?;
        tx.commit().await?;
        Ok(Some(token))
    }

    /// Set once; `false` for an unknown device or a different stored value.
    pub async fn set_device_age_recipient(&self, device_id: &str, recipient: &str) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        let sql = format!(
            "SELECT age_recipient FROM devices WHERE id = ?{}",
            tx.for_update()
        );
        let Some(row) = tx.fetch_optional(&sql, &args![device_id]).await? else {
            return Ok(false);
        };
        if row.opt_text(0)?.is_some_and(|stored| stored != recipient) {
            return Ok(false);
        }
        tx.execute(
            "UPDATE devices SET age_recipient = ? WHERE id = ?",
            &args![recipient, device_id],
        )
        .await?;
        tx.commit().await?;
        Ok(true)
    }

    /// The key of the device assigned now, from its newest completed
    /// registration.
    pub async fn current_device_public_key(&self, apartment: &str) -> Result<Option<String>> {
        let Some(assignment) = self.current_assignment(apartment).await? else {
            return Ok(None);
        };
        self.database()
            .fetch_optional(
                "SELECT public_key FROM device_registrations WHERE device_id = ? \
                 AND apartment_id = ? AND confirmed_at IS NOT NULL \
                 AND token_issued_at IS NOT NULL AND public_key IS NOT NULL \
                 ORDER BY confirmed_at DESC LIMIT 1",
                &args![assignment.device_id, apartment],
            )
            .await?
            .map(|row| row.text(0))
            .transpose()
    }

    pub async fn issue_token_rotation_challenge(
        &self,
        apartment: &str,
        nonce_hash: &str,
        now: Micros,
    ) -> Result<Option<Micros>> {
        let expires = now.plus(TOKEN_NONCE_VALID);
        let updated = self
            .database()
            .execute(
                "UPDATE apartments SET rotation_nonce_hash = ?, rotation_nonce_expires_at = ?, \
                 rotation_nonce_consumed_at = NULL \
                 WHERE id = ? AND reauth_old_token_hash IS NOT NULL",
                &args![nonce_hash, expires, apartment],
            )
            .await?;
        Ok((updated > 0).then_some(expires))
    }

    pub async fn complete_token_rotation(
        &self,
        apartment: &str,
        nonce: &str,
        now: Micros,
    ) -> Result<Option<String>> {
        let token = new_token(apartment)?;
        let mut tx = self.database().begin().await?;
        let updated = tx
            .execute(
                "UPDATE apartments SET token_hash = ?, reauth_old_token_hash = NULL, \
                 rotation_nonce_hash = NULL, rotation_nonce_expires_at = NULL, \
                 rotation_nonce_consumed_at = ? \
                 WHERE id = ? AND reauth_old_token_hash IS NOT NULL AND rotation_nonce_hash = ? \
                 AND rotation_nonce_consumed_at IS NULL AND rotation_nonce_expires_at IS NOT NULL \
                 AND rotation_nonce_expires_at > ?",
                &args![hash_token(&token), now, apartment, hash_token(nonce), now],
            )
            .await?;
        if updated != 1 {
            return Ok(None);
        }
        audit(
            &mut tx,
            Audit {
                user: "agent:token-rotation",
                entity_type: "apartment",
                entity_id: apartment,
                action: "token_rotated",
                reason: None,
                before: Some(Json::Object(vec![("reauth_pending", Json::Bool(true))])),
                after: Some(Json::Object(vec![("reauth_pending", Json::Bool(false))])),
            },
        )
        .await?;
        tx.commit().await?;
        Ok(Some(token))
    }
}
