//! Accounts, roles, sessions, invitations and passkeys: the `ui_*` and
//! `webauthn_*` part of `fleet/storage.py`, with the same statements and
//! transaction boundaries.

use std::time::Duration;

use super::maintenance::end_access_in;
use super::{Audit, Result, Store, audit};
use crate::auth::permission::{Permission, Permissions};
use crate::db::{Arg, Backend, Row, Tx, args};
use crate::pyjson::Json;
use crate::time::Micros;

pub const MAX_ROLE_NAME_LENGTH: usize = 100;

/// `datetime(9999, 1, 1)`: locked by an administrator until further notice.
pub fn manual_lock_until() -> Micros {
    let until = jiff::civil::date(9999, 1, 1).at(0, 0, 0, 0);
    Micros::from_civil(until).unwrap_or(Micros(i64::MAX))
}

/// An account. `Debug` leaves out the password hash and the sealed secret.
#[derive(Clone)]
pub struct User {
    pub id: i64,
    pub username: String,
    pub password_hash: String,
    pub totp_secret: String,
    pub last_totp_step: Option<i64>,
    pub locked_until: Option<Micros>,
    pub role_id: i64,
}

impl std::fmt::Debug for User {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("User")
            .field("id", &self.id)
            .field("role_id", &self.role_id)
            .finish_non_exhaustive()
    }
}

/// A login session. `Debug` leaves out the anti-forgery token and the
/// pending secret.
#[derive(Clone)]
pub struct Session {
    pub id: i64,
    pub user_id: i64,
    pub csrf_token: String,
    pub expires_at: Micros,
    pub last_seen_at: Micros,
    pub reauthenticated_at: Option<Micros>,
    pub pending_totp_secret: Option<String>,
}

impl std::fmt::Debug for Session {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Session")
            .field("id", &self.id)
            .field("user_id", &self.user_id)
            .finish_non_exhaustive()
    }
}

pub struct NewSession<'a> {
    pub user_id: i64,
    pub token_hash: &'a str,
    pub csrf_token: &'a str,
    pub now: Micros,
    pub lifetime: Duration,
    pub user_agent: Option<&'a str>,
}

#[derive(Debug, Clone)]
pub struct Credential {
    pub id: Vec<u8>,
    pub user_id: i64,
    pub public_key: Vec<u8>,
    pub sign_count: i64,
}

#[derive(Debug, Clone)]
pub struct Invitation {
    pub id: i64,
    pub username: String,
    pub role_id: i64,
    pub expires_at: Micros,
    pub used: bool,
}

/// Why a change to accounts or roles did or did not happen.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AdminOutcome {
    Ok,
    UserNotFound,
    RoleNotFound,
    LastManager,
    RoleInUse,
    NameTaken,
    NameEmpty,
    NameTooLong,
    Busy,
}

const USER_COLUMNS: &str =
    "id, username, password_hash, totp_secret, last_totp_step, locked_until, role_id";

fn user(row: &Row) -> Result<User> {
    Ok(User {
        id: row.int(0)?,
        username: row.text(1)?,
        password_hash: row.text(2)?,
        totp_secret: row.text(3)?,
        last_totp_step: row.opt_int(4)?,
        locked_until: row.opt_time(5)?,
        role_id: row.int(6)?,
    })
}

fn busy(result: Result<AdminOutcome>) -> Result<AdminOutcome> {
    match result {
        Err(error) if error.is_busy() => Ok(AdminOutcome::Busy),
        other => other,
    }
}

/// Accounts not locked by hand that may manage accounts.
async fn usable_managers(tx: &mut Tx) -> Result<i64> {
    let row = tx
        .fetch_optional(
            "SELECT COUNT(*) FROM ui_users WHERE role_id IN \
             (SELECT role_id FROM ui_role_permissions WHERE permission = ?) \
             AND (locked_until IS NULL OR locked_until < ?)",
            &args![Permission::UsersManage.name(), manual_lock_until()],
        )
        .await?;
    row.map_or(Ok(0), |row| row.int(0))
}

async fn exists(tx: &mut Tx, table: &str, id: i64) -> Result<bool> {
    let sql = format!("SELECT id FROM {table} WHERE id = ?");
    Ok(tx.fetch_optional(&sql, &args![id]).await?.is_some())
}

async fn set_role_permissions(tx: &mut Tx, role: i64, permissions: Permissions) -> Result<()> {
    for permission in Permission::ALL {
        if permission == Permission::View || permissions.has(permission) {
            tx.execute(
                "INSERT INTO ui_role_permissions (role_id, permission) VALUES (?, ?)",
                &args![role, permission.name()],
            )
            .await?;
        }
    }
    Ok(())
}

async fn drop_passkeys(tx: &mut Tx, user_id: i64) -> Result<()> {
    tx.execute(
        "DELETE FROM webauthn_credentials WHERE user_id = ?",
        &args![user_id],
    )
    .await?;
    Ok(())
}

fn checked_role_name(name: &str) -> std::result::Result<&str, AdminOutcome> {
    let clean = crate::auth::names::strip(name);
    if clean.is_empty() {
        Err(AdminOutcome::NameEmpty)
    } else if clean.chars().count() > MAX_ROLE_NAME_LENGTH {
        Err(AdminOutcome::NameTooLong)
    } else {
        Ok(clean)
    }
}

impl Store {
    /// A transaction in which the account count cannot change under us.
    async fn begin_exclusive(&self) -> Result<Tx> {
        let mut tx = self.database().begin().await?;
        // SQLite's write transaction already excludes every other writer.
        if tx.backend() != Backend::Sqlite {
            tx.fetch_all("SELECT version_num FROM alembic_version FOR UPDATE", &[])
                .await?;
        }
        Ok(tx)
    }

    async fn fetch_user(&self, condition: &str, arg: Arg) -> Result<Option<User>> {
        let sql = format!("SELECT {USER_COLUMNS} FROM ui_users WHERE {condition}");
        self.database()
            .fetch_optional(&sql, &[arg])
            .await?
            .map(|row| user(&row))
            .transpose()
    }

    pub async fn ui_user_by_name(&self, username: &str) -> Result<Option<User>> {
        self.fetch_user("username = ?", username.into()).await
    }

    pub async fn ui_user(&self, id: i64) -> Result<Option<User>> {
        self.fetch_user("id = ?", id.into()).await
    }

    /// `view` for every existing role; nothing for one that is gone.
    pub async fn role_permissions(&self, role_id: i64) -> Result<Permissions> {
        let mut permissions = Permissions::default();
        if !self.role_exists(role_id).await? {
            return Ok(permissions);
        }
        let rows = self
            .database()
            .fetch_all(
                "SELECT permission FROM ui_role_permissions WHERE role_id = ?",
                &args![role_id],
            )
            .await?;
        for row in rows {
            if let Some(permission) = Permission::parse(&row.text(0)?) {
                permissions.insert(permission);
            }
        }
        permissions.insert(Permission::View);
        Ok(permissions)
    }

    pub async fn role_exists(&self, role_id: i64) -> Result<bool> {
        Ok(self
            .database()
            .fetch_optional("SELECT id FROM ui_roles WHERE id = ?", &args![role_id])
            .await?
            .is_some())
    }

    // --- Sessions ---------------------------------------------------------

    pub async fn ui_session(&self, token_hash: &str) -> Result<Option<Session>> {
        self.database()
            .fetch_optional(
                "SELECT id, user_id, csrf_token, expires_at, last_seen_at, \
                 reauthenticated_at, pending_totp_secret FROM ui_sessions WHERE token_hash = ?",
                &args![token_hash],
            )
            .await?
            .map(|row| {
                Ok(Session {
                    id: row.int(0)?,
                    user_id: row.int(1)?,
                    csrf_token: row.text(2)?,
                    expires_at: row.time(3)?,
                    last_seen_at: row.time(4)?,
                    reauthenticated_at: row.opt_time(5)?,
                    pending_totp_secret: row.opt_text(6)?,
                })
            })
            .transpose()
    }

    /// Creates a session if the account still has the credentials that were
    /// checked (`same` compares the stored secret with the checked one) and
    /// has not been locked by hand meanwhile.
    pub async fn create_ui_session(
        &self,
        session: NewSession<'_>,
        password_hash: &str,
        same: impl Fn(&str) -> bool,
    ) -> Result<bool> {
        let mut tx = self.begin_exclusive().await?;
        let sql = format!("SELECT {USER_COLUMNS} FROM ui_users WHERE id = ?");
        let current = tx
            .fetch_optional(&sql, &args![session.user_id])
            .await?
            .map(|row| user(&row))
            .transpose()?;
        let unchanged = current.is_some_and(|user| {
            user.password_hash == password_hash
                && same(&user.totp_secret)
                && user
                    .locked_until
                    .is_none_or(|until| until < manual_lock_until())
        });
        if !unchanged {
            return Ok(false);
        }
        tx.execute(
            "INSERT INTO ui_sessions (token_hash, user_id, csrf_token, created_at, expires_at, \
             last_seen_at, user_agent) VALUES (?, ?, ?, ?, ?, ?, ?)",
            &args![
                session.token_hash,
                session.user_id,
                session.csrf_token,
                session.now,
                session.now.plus(session.lifetime),
                session.now,
                session.user_agent,
            ],
        )
        .await?;
        tx.commit().await?;
        Ok(true)
    }

    pub async fn touch_ui_session(&self, id: i64, now: Micros) -> Result<()> {
        self.database()
            .execute(
                "UPDATE ui_sessions SET last_seen_at = ? WHERE id = ?",
                &args![now, id],
            )
            .await?;
        Ok(())
    }

    pub async fn delete_ui_session(&self, token_hash: &str) -> Result<()> {
        self.database()
            .execute(
                "DELETE FROM ui_sessions WHERE token_hash = ?",
                &args![token_hash],
            )
            .await?;
        Ok(())
    }

    /// One of the account's own sessions, or with `others` all but that one.
    pub async fn revoke_ui_sessions(
        &self,
        user_id: i64,
        session_id: i64,
        others: bool,
    ) -> Result<u64> {
        let mut tx = self.begin_exclusive().await?;
        let sql = if others {
            "DELETE FROM ui_sessions WHERE user_id = ? AND id <> ?"
        } else {
            "DELETE FROM ui_sessions WHERE user_id = ? AND id = ?"
        };
        let removed = tx.execute(sql, &args![user_id, session_id]).await?;
        tx.commit().await?;
        Ok(removed)
    }

    // --- Failures, lockout and the address throttle -------------------------

    /// Counts a failed login. `true` when this one locked the account.
    pub async fn record_login_failure(
        &self,
        user_id: i64,
        now: Micros,
        threshold: i64,
        window: Duration,
        lock: Duration,
    ) -> Result<bool> {
        let deadline = now.minus(window);
        let mut tx = self.database().begin().await?;
        // The counter is assigned first: the start of the window, which it
        // reads, changes after it.
        let updated = tx
            .execute(
                "UPDATE ui_users SET failed_attempts = CASE \
                   WHEN locked_until IS NOT NULL AND locked_until > ? THEN failed_attempts \
                   WHEN failure_window_started_at IS NULL OR failure_window_started_at < ? THEN 1 \
                   ELSE failed_attempts + 1 END, \
                 failure_window_started_at = CASE \
                   WHEN locked_until IS NOT NULL AND locked_until > ? \
                     THEN failure_window_started_at \
                   WHEN failure_window_started_at IS NULL OR failure_window_started_at < ? THEN ? \
                   ELSE failure_window_started_at END \
                 WHERE id = ?",
                &args![now, deadline, now, deadline, now, user_id],
            )
            .await?;
        if updated == 0 {
            return Ok(false);
        }
        let Some(row) = tx
            .fetch_optional(
                "SELECT failed_attempts, locked_until FROM ui_users WHERE id = ?",
                &args![user_id],
            )
            .await?
        else {
            return Ok(false);
        };
        let already = row.opt_time(1)?.is_some_and(|until| until > now);
        let lock_now = !already && row.int(0)? >= threshold;
        if lock_now {
            tx.execute(
                "UPDATE ui_users SET locked_until = ? WHERE id = ?",
                &args![now.plus(lock), user_id],
            )
            .await?;
        }
        tx.commit().await?;
        Ok(lock_now)
    }

    /// Takes a time step for good: `false` if it, or a later one, was used
    /// already, the account was locked by hand, or the secret changed.
    pub async fn record_totp_success(
        &self,
        user_id: i64,
        step: i64,
        expected_secret: &str,
        same: impl Fn(&str) -> bool,
    ) -> Result<bool> {
        const UPDATE: &str = "UPDATE ui_users SET failed_attempts = 0, locked_until = NULL, \
             failure_window_started_at = NULL, last_totp_step = ? \
             WHERE id = ? AND (last_totp_step IS NULL OR last_totp_step < ?) \
             AND (locked_until IS NULL OR locked_until < ?) AND totp_secret = ?";
        let mut tx = self.database().begin().await?;
        let mut written = tx
            .execute(
                UPDATE,
                &args![step, user_id, step, manual_lock_until(), expected_secret],
            )
            .await?;
        if written == 0 {
            // A key rotation may have sealed the same secret anew meanwhile.
            let current = tx
                .fetch_optional(
                    "SELECT totp_secret FROM ui_users WHERE id = ?",
                    &args![user_id],
                )
                .await?
                .map(|row| row.text(0))
                .transpose()?;
            if let Some(current) = current.filter(|c| c != expected_secret && same(c)) {
                written = tx
                    .execute(
                        UPDATE,
                        &args![step, user_id, step, manual_lock_until(), current],
                    )
                    .await?;
            }
        }
        tx.commit().await?;
        Ok(written > 0)
    }

    /// As [`Self::record_totp_success`] for a passkey as second factor.
    pub async fn record_passkey_success(&self, user_id: i64) -> Result<bool> {
        let updated = self
            .database()
            .execute(
                "UPDATE ui_users SET failed_attempts = 0, locked_until = NULL, \
                 failure_window_started_at = NULL \
                 WHERE id = ? AND (locked_until IS NULL OR locked_until < ?)",
                &args![user_id, manual_lock_until()],
            )
            .await?;
        Ok(updated == 1)
    }

    // --- Passkeys -----------------------------------------------------------

    /// Stores a single-use challenge; expired and used ones are removed.
    pub async fn create_challenge(
        &self,
        purpose: &str,
        user_id: Option<i64>,
        challenge: &[u8],
        binding: &str,
        now: Micros,
        lifetime: Duration,
    ) -> Result<i64> {
        let mut tx = self.database().begin().await?;
        tx.execute(
            "DELETE FROM webauthn_challenges WHERE expires_at <= ? OR consumed = ?",
            &args![now, true],
        )
        .await?;
        let row = tx
            .fetch_optional(
                "INSERT INTO webauthn_challenges \
                 (purpose, user_id, challenge, binding, created_at, expires_at, consumed) \
                 VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
                &args![
                    purpose,
                    user_id,
                    challenge.to_vec(),
                    binding,
                    now,
                    now.plus(lifetime),
                    false
                ],
            )
            .await?;
        let id = row.map_or(Ok(0), |row| row.int(0))?;
        tx.commit().await?;
        Ok(id)
    }

    /// Takes a challenge for good: only once, only for its purpose and the
    /// browser or session it was made for, only while it lives.
    pub async fn consume_challenge(
        &self,
        id: i64,
        purpose: &str,
        binding: &str,
        now: Micros,
    ) -> Result<Option<Vec<u8>>> {
        let mut tx = self.database().begin().await?;
        let taken = tx
            .execute(
                "UPDATE webauthn_challenges SET consumed = ? WHERE id = ? AND purpose = ? \
                 AND binding = ? AND consumed = ? AND expires_at > ?",
                &args![true, id, purpose, binding, false, now],
            )
            .await?;
        if taken != 1 {
            return Ok(None);
        }
        let challenge = tx
            .fetch_optional(
                "SELECT challenge FROM webauthn_challenges WHERE id = ?",
                &args![id],
            )
            .await?
            .map(|row| row.bytes(0))
            .transpose()?;
        tx.commit().await?;
        Ok(challenge)
    }

    pub async fn credential(&self, id: &[u8]) -> Result<Option<Credential>> {
        self.database()
            .fetch_optional(
                "SELECT id, user_id, public_key, sign_count FROM webauthn_credentials \
                 WHERE id = ?",
                &args![id.to_vec()],
            )
            .await?
            .map(|row| {
                Ok(Credential {
                    id: row.bytes(0)?,
                    user_id: row.int(1)?,
                    public_key: row.bytes(2)?,
                    sign_count: row.int(3)?,
                })
            })
            .transpose()
    }

    pub async fn credential_ids(&self, user_id: i64) -> Result<Vec<Vec<u8>>> {
        self.database()
            .fetch_all(
                "SELECT id FROM webauthn_credentials WHERE user_id = ? ORDER BY created_at",
                &args![user_id],
            )
            .await?
            .iter()
            .map(|row| row.bytes(0))
            .collect()
    }

    /// Stores a new passkey with its audit row, `false` if the id exists.
    pub async fn create_credential(
        &self,
        credential: &Credential,
        label: &str,
        username: &str,
        now: Micros,
    ) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        let inserted = tx
            .execute(
                "INSERT INTO webauthn_credentials \
                 (id, user_id, public_key, sign_count, transports, label, created_at, \
                 last_used_at) VALUES (?, ?, ?, ?, NULL, ?, ?, NULL)",
                &args![
                    credential.id.clone(),
                    credential.user_id,
                    credential.public_key.clone(),
                    credential.sign_count,
                    label,
                    now,
                ],
            )
            .await;
        match inserted {
            Err(error) if error.is_unique_violation() => return Ok(false),
            other => other?,
        };
        passkey_audit(&mut tx, username, "created", &credential.id, label).await?;
        tx.commit().await?;
        Ok(true)
    }

    /// Moves the counter forward; `false` when somebody else already did.
    pub async fn update_sign_count(&self, id: &[u8], count: i64, now: Micros) -> Result<bool> {
        let database = self.database();
        let updated = if count == 0 {
            database
                .execute(
                    "UPDATE webauthn_credentials SET sign_count = ?, last_used_at = ? \
                     WHERE id = ?",
                    &args![count, now, id.to_vec()],
                )
                .await?
        } else {
            database
                .execute(
                    "UPDATE webauthn_credentials SET sign_count = ?, last_used_at = ? \
                     WHERE id = ? AND sign_count < ?",
                    &args![count, now, id.to_vec(), count],
                )
                .await?
        };
        Ok(updated > 0)
    }

    /// Removes one of the account's own passkeys, with its audit row.
    pub async fn delete_credential(&self, id: &[u8], user_id: i64, username: &str) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        let removed = tx
            .execute(
                "DELETE FROM webauthn_credentials WHERE id = ? AND user_id = ?",
                &args![id.to_vec(), user_id],
            )
            .await?;
        if removed == 0 {
            return Ok(false);
        }
        passkey_audit(&mut tx, username, "deleted", id, "").await?;
        tx.commit().await?;
        Ok(true)
    }

    // --- The account page -----------------------------------------------------

    pub async fn update_ui_profile(
        &self,
        user_id: i64,
        display_name: &str,
        email: &str,
    ) -> Result<()> {
        let set = |value: &str| (!value.is_empty()).then(|| value.to_owned());
        self.database()
            .execute(
                "UPDATE ui_users SET display_name = ?, email = ? WHERE id = ?",
                &args![set(display_name), set(email), user_id],
            )
            .await?;
        Ok(())
    }

    /// Stores the new password and ends every session of the account, if the
    /// old one is still the one that was checked.
    pub async fn change_ui_password(
        &self,
        user_id: i64,
        session_id: i64,
        previous_hash: &str,
        new_hash: &str,
    ) -> Result<bool> {
        let mut tx = self.begin_exclusive().await?;
        let own = tx
            .fetch_optional(
                "SELECT id FROM ui_sessions WHERE id = ? AND user_id = ?",
                &args![session_id, user_id],
            )
            .await?
            .is_some();
        if !own {
            return Ok(false);
        }
        let changed = tx
            .execute(
                "UPDATE ui_users SET password_hash = ? WHERE id = ? AND password_hash = ?",
                &args![new_hash, user_id, previous_hash],
            )
            .await?;
        if changed != 1 {
            return Ok(false);
        }
        tx.execute("DELETE FROM ui_sessions WHERE user_id = ?", &args![user_id])
            .await?;
        tx.commit().await?;
        Ok(true)
    }

    pub async fn mark_reauthenticated(
        &self,
        user_id: i64,
        session_id: i64,
        now: Micros,
        same: impl Fn(&str) -> bool,
    ) -> Result<bool> {
        let mut tx = self.begin_exclusive().await?;
        let secret = tx
            .fetch_optional(
                "SELECT totp_secret FROM ui_users WHERE id = ?",
                &args![user_id],
            )
            .await?
            .map(|row| row.text(0))
            .transpose()?;
        if !secret.is_some_and(|secret| same(&secret)) {
            return Ok(false);
        }
        let updated = tx
            .execute(
                "UPDATE ui_sessions SET reauthenticated_at = ?, pending_totp_secret = NULL \
                 WHERE id = ? AND user_id = ?",
                &args![now, session_id, user_id],
            )
            .await?;
        if updated != 1 {
            return Ok(false);
        }
        tx.commit().await?;
        Ok(true)
    }

    /// Sets (if none is pending) or clears the secret being enrolled, only
    /// for a session confirmed since `fresh_since`.
    pub async fn stage_totp(
        &self,
        user_id: i64,
        session_id: i64,
        sealed: Option<&str>,
        fresh_since: Micros,
    ) -> Result<bool> {
        let mut tx = self.begin_exclusive().await?;
        let row = tx
            .fetch_optional(
                "SELECT pending_totp_secret FROM ui_sessions \
                 WHERE id = ? AND user_id = ? AND reauthenticated_at >= ?",
                &args![session_id, user_id, fresh_since],
            )
            .await?;
        let Some(row) = row else {
            return Ok(false);
        };
        if sealed.is_none() || row.opt_text(0)?.is_none() {
            tx.execute(
                "UPDATE ui_sessions SET pending_totp_secret = ? WHERE id = ?",
                &args![sealed, session_id],
            )
            .await?;
        }
        tx.commit().await?;
        Ok(true)
    }

    /// Makes the enrolled secret the account's one.
    pub async fn replace_totp(
        &self,
        user_id: i64,
        session_id: i64,
        pending: &str,
        fresh_since: Micros,
        sealed: &str,
        step: i64,
    ) -> Result<bool> {
        let mut tx = self.begin_exclusive().await?;
        let current = tx
            .fetch_optional(
                "SELECT id FROM ui_sessions WHERE id = ? AND user_id = ? \
                 AND pending_totp_secret = ? AND reauthenticated_at >= ?",
                &args![session_id, user_id, pending, fresh_since],
            )
            .await?;
        if current.is_none() || !exists(&mut tx, "ui_users", user_id).await? {
            return Ok(false);
        }
        tx.execute(
            "UPDATE ui_users SET totp_secret = ?, last_totp_step = ? WHERE id = ?",
            &args![sealed, step, user_id],
        )
        .await?;
        tx.execute(
            "UPDATE ui_sessions SET pending_totp_secret = NULL, reauthenticated_at = NULL \
             WHERE user_id = ?",
            &args![user_id],
        )
        .await?;
        tx.commit().await?;
        Ok(true)
    }

    // --- Accounts and roles -----------------------------------------------

    pub async fn create_role(&self, name: &str, permissions: Permissions) -> Result<AdminOutcome> {
        let clean = match checked_role_name(name) {
            Ok(clean) => clean,
            Err(outcome) => return Ok(outcome),
        };
        let mut tx = self.database().begin().await?;
        let row = tx
            .fetch_optional(
                "INSERT INTO ui_roles (name, created_at) VALUES (?, ?) RETURNING id",
                &args![clean, Micros::now()],
            )
            .await;
        let id = match row {
            Err(error) if error.is_unique_violation() => return Ok(AdminOutcome::NameTaken),
            other => other?.map_or(Ok(0), |row| row.int(0))?,
        };
        set_role_permissions(&mut tx, id, permissions).await?;
        tx.commit().await?;
        Ok(AdminOutcome::Ok)
    }

    pub async fn update_role(
        &self,
        role_id: i64,
        name: &str,
        permissions: Permissions,
    ) -> Result<AdminOutcome> {
        let clean = match checked_role_name(name) {
            Ok(clean) => clean,
            Err(outcome) => return Ok(outcome),
        };
        let update = async {
            let mut tx = self.begin_exclusive().await?;
            if !exists(&mut tx, "ui_roles", role_id).await? {
                return Ok(AdminOutcome::RoleNotFound);
            }
            let before = usable_managers(&mut tx).await?;
            tx.execute(
                "UPDATE ui_roles SET name = ? WHERE id = ?",
                &args![clean, role_id],
            )
            .await?;
            tx.execute(
                "DELETE FROM ui_role_permissions WHERE role_id = ?",
                &args![role_id],
            )
            .await?;
            set_role_permissions(&mut tx, role_id, permissions).await?;
            if !permissions.has(Permission::MaintenanceMcp) {
                let now = Micros::now();
                let members = tx
                    .fetch_all("SELECT id FROM ui_users WHERE role_id = ?", &args![role_id])
                    .await?;
                for member in &members {
                    end_access_in(&mut tx, member.int(0)?, now).await?;
                }
            }
            if before > 0 && usable_managers(&mut tx).await? == 0 {
                return Ok(AdminOutcome::LastManager);
            }
            tx.commit().await?;
            Ok(AdminOutcome::Ok)
        };
        match busy(update.await) {
            Err(error) if error.is_unique_violation() => Ok(AdminOutcome::NameTaken),
            other => other,
        }
    }

    pub async fn delete_role(&self, role_id: i64) -> Result<AdminOutcome> {
        busy(
            async {
                let mut tx = self.begin_exclusive().await?;
                if !exists(&mut tx, "ui_roles", role_id).await? {
                    return Ok(AdminOutcome::RoleNotFound);
                }
                let used = tx
                    .fetch_optional(
                        "SELECT (SELECT COUNT(*) FROM ui_users WHERE role_id = ?) + \
                         (SELECT COUNT(*) FROM ui_invitations WHERE role_id = ? \
                         AND used_at IS NULL)",
                        &args![role_id, role_id],
                    )
                    .await?
                    .map_or(Ok(0), |row| row.int(0))?;
                if used > 0 {
                    return Ok(AdminOutcome::RoleInUse);
                }
                for sql in [
                    "DELETE FROM ui_role_permissions WHERE role_id = ?",
                    "DELETE FROM ui_invitations WHERE role_id = ?",
                    "DELETE FROM ui_roles WHERE id = ?",
                ] {
                    tx.execute(sql, &args![role_id]).await?;
                }
                tx.commit().await?;
                Ok(AdminOutcome::Ok)
            }
            .await,
        )
    }

    pub async fn change_user_role(&self, user_id: i64, role_id: i64) -> Result<AdminOutcome> {
        busy(
            async {
                let mut tx = self.begin_exclusive().await?;
                if !exists(&mut tx, "ui_users", user_id).await? {
                    return Ok(AdminOutcome::UserNotFound);
                }
                if !exists(&mut tx, "ui_roles", role_id).await? {
                    return Ok(AdminOutcome::RoleNotFound);
                }
                let before = usable_managers(&mut tx).await?;
                tx.execute(
                    "UPDATE ui_users SET role_id = ? WHERE id = ?",
                    &args![role_id, user_id],
                )
                .await?;
                let maintains = tx
                    .fetch_optional(
                        "SELECT role_id FROM ui_role_permissions \
                         WHERE role_id = ? AND permission = ?",
                        &args![role_id, Permission::MaintenanceMcp.name()],
                    )
                    .await?
                    .is_some();
                if !maintains {
                    end_access_in(&mut tx, user_id, Micros::now()).await?;
                }
                if before > 0 && usable_managers(&mut tx).await? == 0 {
                    return Ok(AdminOutcome::LastManager);
                }
                tx.commit().await?;
                Ok(AdminOutcome::Ok)
            }
            .await,
        )
    }

    /// Locks by hand and ends every session.
    pub async fn lock_user(&self, user_id: i64) -> Result<AdminOutcome> {
        busy(
            async {
                let mut tx = self.begin_exclusive().await?;
                if !exists(&mut tx, "ui_users", user_id).await? {
                    return Ok(AdminOutcome::UserNotFound);
                }
                let before = usable_managers(&mut tx).await?;
                tx.execute(
                    "UPDATE ui_users SET locked_until = ? WHERE id = ?",
                    &args![manual_lock_until(), user_id],
                )
                .await?;
                tx.execute("DELETE FROM ui_sessions WHERE user_id = ?", &args![user_id])
                    .await?;
                if before > 0 && usable_managers(&mut tx).await? == 0 {
                    return Ok(AdminOutcome::LastManager);
                }
                tx.commit().await?;
                Ok(AdminOutcome::Ok)
            }
            .await,
        )
    }

    pub async fn unlock_user(&self, user_id: i64) -> Result<()> {
        self.database()
            .execute(
                "UPDATE ui_users SET locked_until = NULL, failed_attempts = 0, \
                 failure_window_started_at = NULL WHERE id = ?",
                &args![user_id],
            )
            .await?;
        Ok(())
    }

    /// Removes the account with its sessions, passkeys and maintenance access.
    pub async fn remove_user(&self, user_id: i64) -> Result<AdminOutcome> {
        busy(
            async {
                let mut tx = self.begin_exclusive().await?;
                if !exists(&mut tx, "ui_users", user_id).await? {
                    return Ok(AdminOutcome::UserNotFound);
                }
                let before = usable_managers(&mut tx).await?;
                tx.execute("DELETE FROM ui_sessions WHERE user_id = ?", &args![user_id])
                    .await?;
                drop_passkeys(&mut tx, user_id).await?;
                end_access_in(&mut tx, user_id, Micros::now()).await?;
                tx.execute("DELETE FROM ui_users WHERE id = ?", &args![user_id])
                    .await?;
                if before > 0 && usable_managers(&mut tx).await? == 0 {
                    return Ok(AdminOutcome::LastManager);
                }
                tx.commit().await?;
                Ok(AdminOutcome::Ok)
            }
            .await,
        )
    }

    /// Whether no other account that is not locked by hand may manage
    /// accounts, although this one may.
    pub async fn is_last_manager(&self, user_id: i64) -> Result<bool> {
        let Some(target) = self.ui_user(user_id).await? else {
            return Ok(false);
        };
        if !self
            .role_permissions(target.role_id)
            .await?
            .has(Permission::UsersManage)
        {
            return Ok(false);
        }
        let others = self
            .database()
            .fetch_optional(
                "SELECT COUNT(*) FROM ui_users WHERE id <> ? \
                 AND (locked_until IS NULL OR locked_until < ?) AND role_id IN \
                 (SELECT role_id FROM ui_role_permissions WHERE permission = ?)",
                &args![user_id, manual_lock_until(), Permission::UsersManage.name()],
            )
            .await?
            .map_or(Ok(0), |row| row.int(0))?;
        Ok(others == 0)
    }

    // --- Invitations --------------------------------------------------------

    pub async fn create_invitation(
        &self,
        username: &str,
        role_id: i64,
        token_hash: &str,
        created_by: i64,
        now: Micros,
        lifetime: Duration,
    ) -> Result<()> {
        self.database()
            .execute(
                "INSERT INTO ui_invitations (username, role_id, token_hash, created_by, \
                 created_at, expires_at, used_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                &args![
                    username,
                    role_id,
                    token_hash,
                    created_by,
                    now,
                    now.plus(lifetime)
                ],
            )
            .await?;
        Ok(())
    }

    pub async fn invitation(&self, token_hash: &str) -> Result<Option<Invitation>> {
        self.database()
            .fetch_optional(
                "SELECT id, username, role_id, expires_at, used_at FROM ui_invitations \
                 WHERE token_hash = ?",
                &args![token_hash],
            )
            .await?
            .map(|row| {
                Ok(Invitation {
                    id: row.int(0)?,
                    username: row.text(1)?,
                    role_id: row.int(2)?,
                    expires_at: row.time(3)?,
                    used: row.opt_time(4)?.is_some(),
                })
            })
            .transpose()
    }

    pub async fn revoke_invitation(&self, id: i64) -> Result<bool> {
        let removed = self
            .database()
            .execute(
                "DELETE FROM ui_invitations WHERE id = ? AND used_at IS NULL",
                &args![id],
            )
            .await?;
        Ok(removed == 1)
    }

    /// Uses the invitation up and creates its account; `None` when it was
    /// used meanwhile or the name is taken. `seal` encrypts the secret for
    /// the new account number.
    pub async fn redeem_invitation(
        &self,
        invitation: &Invitation,
        password_hash: &str,
        step: i64,
        now: Micros,
        seal: impl Fn(i64) -> Option<String>,
    ) -> Result<Option<i64>> {
        let mut tx = self.database().begin().await?;
        let taken = tx
            .execute(
                "UPDATE ui_invitations SET used_at = ? WHERE id = ? AND used_at IS NULL",
                &args![now, invitation.id],
            )
            .await?;
        if taken != 1 {
            return Ok(None);
        }
        let inserted = tx
            .fetch_optional(
                "INSERT INTO ui_users (username, password_hash, totp_secret, last_totp_step, \
                 failed_attempts, locked_until, failure_window_started_at, created_at, role_id) \
                 VALUES (?, ?, '', ?, 0, NULL, NULL, ?, ?) RETURNING id",
                &args![
                    &invitation.username,
                    password_hash,
                    step,
                    now,
                    invitation.role_id
                ],
            )
            .await;
        let id = match inserted {
            Err(error) if error.is_unique_violation() => return Ok(None),
            other => other?.map_or(Ok(0), |row| row.int(0))?,
        };
        let Some(sealed) = seal(id) else {
            return Ok(None);
        };
        tx.execute(
            "UPDATE ui_users SET totp_secret = ? WHERE id = ?",
            &args![sealed, id],
        )
        .await?;
        // The number may have belonged to a removed account.
        drop_passkeys(&mut tx, id).await?;
        end_access_in(&mut tx, id, now).await?;
        tx.commit().await?;
        Ok(Some(id))
    }
}

async fn passkey_audit(
    tx: &mut Tx,
    username: &str,
    action: &str,
    credential_id: &[u8],
    label: &str,
) -> Result<()> {
    audit(
        tx,
        Audit {
            user: username,
            entity_type: "webauthn_credential",
            entity_id: &crate::crypto::hex(credential_id),
            action,
            reason: None,
            before: None,
            after: Some(Json::Object(vec![("label", Json::Str(label.to_owned()))])),
        },
    )
    .await
}
