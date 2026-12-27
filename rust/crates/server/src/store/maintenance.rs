//! The tables of migrations 0025/0026, written as `fleet/maintenance.py` writes
//! them: the same rows and the same transaction boundaries.

use fleet_protocol::maintenance::{MaintenanceRequest, MaintenanceTool};

use super::Store;
use crate::db::{DbError, Result, Row, Tx, args};
use crate::maintenance::rules::revocation_request;
use crate::time::Micros;

pub struct NewGrant<'a> {
    pub grant_id: &'a str,
    pub apartment_id: &'a str,
    pub user_id: i64,
    pub username: &'a str,
    pub reason: &'a str,
    /// Comma separated.
    pub classes: &'a str,
    pub created_at: Micros,
    pub expires_at: Micros,
    pub payload: &'a str,
    pub signature: &'a str,
}

/// One grant ending early, with the request that tells the gateway.
pub struct Revocation<'a> {
    pub grant_id: &'a str,
    pub revoked_by: &'a str,
    pub at: Micros,
    pub request_id: &'a str,
    pub body: &'a str,
    pub expires_at: Micros,
}

pub struct GrantRow {
    pub grant_id: String,
    pub apartment_id: String,
    pub user_id: i64,
    pub username: String,
    pub reason: String,
    pub classes: String,
    pub expires_at: Micros,
    pub payload: String,
    pub signature: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TokenRow {
    pub id: i64,
    pub created_at: Micros,
    pub expires_at: Micros,
}

#[derive(Debug, Clone, Copy)]
pub struct NewAudit<'a> {
    pub person: &'a str,
    pub apartment_id: &'a str,
    pub grant_id: Option<&'a str>,
    pub tool: &'a str,
    pub status: &'a str,
    pub at: Micros,
    pub command: Option<&'a str>,
    pub exit_code: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuditRow {
    pub at: Micros,
    pub person: String,
    pub apartment_id: String,
    pub grant_id: Option<String>,
    pub tool: String,
    pub status: String,
    pub command: Option<String>,
    pub exit_code: Option<i64>,
}

const INSERT_REQUEST: &str = "INSERT INTO maintenance_requests (request_id, apartment_id, body, \
     created_at, expires_at) VALUES (?, ?, ?, ?, ?)";
const INSERT_AUDIT: &str = "INSERT INTO maintenance_audit (at, person, apartment_id, grant_id, \
     tool, status, command, exit_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?)";

async fn revoke_in(tx: &mut Tx, revocation: Revocation<'_>) -> Result<bool> {
    let sql = format!(
        "SELECT apartment_id, revoked_at FROM maintenance_grants WHERE grant_id = ?{}",
        tx.for_update()
    );
    let Some(row) = tx.fetch_optional(&sql, &args![revocation.grant_id]).await? else {
        return Ok(false);
    };
    if row.opt_time(1)?.is_some() {
        return Ok(false);
    }
    let apartment = row.text(0)?;
    tx.execute(
        "UPDATE maintenance_grants SET revoked_at = ?, revoked_by = ? WHERE grant_id = ?",
        &args![revocation.at, revocation.revoked_by, revocation.grant_id],
    )
    .await?;
    tx.execute(
        INSERT_REQUEST,
        &args![
            revocation.request_id,
            &*apartment,
            revocation.body,
            revocation.at,
            revocation.expires_at
        ],
    )
    .await?;
    tx.execute(
        INSERT_AUDIT,
        &args![
            revocation.at,
            first_chars(revocation.revoked_by, 255),
            first_chars(&apartment, 128),
            Some(revocation.grant_id),
            "grant",
            "revoked",
            None::<&str>,
            None::<i64>,
        ],
    )
    .await?;
    Ok(true)
}

/// Removes the account's MCP tokens and revokes its running grants, as part of
/// the change to the account that is under way in `tx`.
pub(super) async fn end_access_in(tx: &mut Tx, user_id: i64, now: Micros) -> Result<()> {
    tx.execute(
        "DELETE FROM maintenance_mcp_tokens WHERE user_id = ?",
        &args![user_id],
    )
    .await?;
    let running = tx
        .fetch_all(
            "SELECT grant_id, username FROM maintenance_grants \
             WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?",
            &args![user_id, now],
        )
        .await?;
    for row in &running {
        let (grant_id, username) = (row.text(0)?, row.text(1)?);
        let (request_id, body, expires_at) = revocation_request(&grant_id, now)
            .map_err(|_| DbError::other("no revocation request"))?;
        revoke_in(
            tx,
            Revocation {
                grant_id: &grant_id,
                revoked_by: &username,
                at: now,
                request_id: &request_id,
                body: &body,
                expires_at,
            },
        )
        .await?;
    }
    Ok(())
}

fn first_chars(value: &str, count: usize) -> &str {
    value
        .char_indices()
        .nth(count)
        .map_or(value, |(end, _)| &value[..end])
}

fn token_row(row: &Row) -> Result<TokenRow> {
    Ok(TokenRow {
        id: row.int(0)?,
        created_at: row.time(1)?,
        expires_at: row.time(2)?,
    })
}

/// Owner, whether it is answered, and whether it is a revocation.
async fn lock_request(
    tx: &mut Tx,
    request_id: &str,
) -> Result<Option<(String, bool, MaintenanceRequest)>> {
    let sql = format!(
        "SELECT apartment_id, result_at, body FROM maintenance_requests WHERE request_id = ?{}",
        tx.for_update()
    );
    tx.fetch_optional(&sql, &args![request_id])
        .await?
        .map(|row| {
            let request: MaintenanceRequest = serde_json::from_str(&row.text(2)?)
                .map_err(|_| DbError::other("stored maintenance request is invalid"))?;
            Ok((row.text(0)?, row.opt_time(1)?.is_some(), request))
        })
        .transpose()
}

impl Store {
    /// `false`, nothing stored, for an unknown or retired apartment.
    pub async fn insert_maintenance_grant(&self, grant: NewGrant<'_>) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        let sql = format!(
            "SELECT state FROM apartments WHERE id = ?{}",
            tx.for_update()
        );
        match tx.fetch_optional(&sql, &args![grant.apartment_id]).await? {
            Some(row) if row.text(0)? != "retired" => {}
            _ => return Ok(false),
        }
        tx.execute(
            "INSERT INTO maintenance_grants (grant_id, apartment_id, user_id, username, \
                 reason, classes, created_at, expires_at, payload, signature) \
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            &args![
                grant.grant_id,
                grant.apartment_id,
                grant.user_id,
                grant.username,
                grant.reason,
                grant.classes,
                grant.created_at,
                grant.expires_at,
                grant.payload,
                grant.signature,
            ],
        )
        .await?;
        tx.commit().await?;
        Ok(true)
    }

    /// Neither revoked nor expired, oldest first.
    pub async fn active_maintenance_grants(
        &self,
        now: Micros,
        user_id: Option<i64>,
    ) -> Result<Vec<GrantRow>> {
        const SELECT: &str = "SELECT grant_id, apartment_id, user_id, username, reason, classes, \
             expires_at, payload, signature FROM maintenance_grants \
             WHERE revoked_at IS NULL AND expires_at > ?";
        let rows = match user_id {
            None => {
                let sql = format!("{SELECT} ORDER BY created_at");
                self.database().fetch_all(&sql, &args![now]).await?
            }
            Some(user) => {
                let sql = format!("{SELECT} AND user_id = ? ORDER BY created_at");
                self.database().fetch_all(&sql, &args![now, user]).await?
            }
        };
        rows.iter()
            .map(|row| {
                Ok(GrantRow {
                    grant_id: row.text(0)?,
                    apartment_id: row.text(1)?,
                    user_id: row.int(2)?,
                    username: row.text(3)?,
                    reason: row.text(4)?,
                    classes: row.text(5)?,
                    expires_at: row.time(6)?,
                    payload: row.text(7)?,
                    signature: row.text(8)?,
                })
            })
            .collect()
    }

    /// Marks the grant revoked, queues the request and writes the audit row in
    /// one transaction; `false` for an unknown or already revoked grant.
    pub async fn revoke_maintenance_grant(&self, revocation: Revocation<'_>) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        let revoked = revoke_in(&mut tx, revocation).await?;
        if revoked {
            tx.commit().await?;
        }
        Ok(revoked)
    }

    pub async fn end_maintenance_access(&self, user_id: i64, now: Micros) -> Result<()> {
        let mut tx = self.database().begin().await?;
        end_access_in(&mut tx, user_id, now).await?;
        tx.commit().await
    }

    pub async fn insert_maintenance_request(
        &self,
        request_id: &str,
        apartment: &str,
        body: &str,
        created_at: Micros,
        expires_at: Micros,
    ) -> Result<()> {
        self.database()
            .execute(
                INSERT_REQUEST,
                &args![request_id, apartment, body, created_at, expires_at],
            )
            .await?;
        Ok(())
    }

    /// The unanswered, unexpired requests of one apartment, mapped by `parse`,
    /// which also names the grant a call runs under; marks them delivered. A
    /// call whose grant is revoked or unknown is left out and not marked. A
    /// body `parse` rejects fails the whole call and marks nothing.
    pub async fn pending_maintenance_requests<T>(
        &self,
        apartment: &str,
        now: Micros,
        parse: impl Fn(&str) -> Option<(Option<String>, T)>,
    ) -> Result<Vec<T>> {
        // Reading first keeps the idle poll of an open stream free of a write
        // lock.
        let rows = self
            .database()
            .fetch_all(
                "SELECT request_id, body, delivered_at FROM maintenance_requests \
                 WHERE apartment_id = ? AND result_at IS NULL AND expires_at > ? \
                 ORDER BY created_at",
                &args![apartment, now],
            )
            .await?;
        let mut pending = Vec::with_capacity(rows.len());
        let mut undelivered = Vec::new();
        for row in &rows {
            let body = row.text(1)?;
            let (grant_id, request) = parse(&body)
                .ok_or_else(|| DbError::other("stored maintenance request is invalid"))?;
            if let Some(grant_id) = grant_id
                && !self.maintenance_grant_stands(&grant_id).await?
            {
                continue;
            }
            pending.push(request);
            if row.opt_time(2)?.is_none() {
                undelivered.push(row.text(0)?);
            }
        }
        if !undelivered.is_empty() {
            let mut tx = self.database().begin().await?;
            for request_id in undelivered {
                tx.execute(
                    "UPDATE maintenance_requests SET delivered_at = ? \
                     WHERE request_id = ? AND delivered_at IS NULL",
                    &args![now, request_id],
                )
                .await?;
            }
            tx.commit().await?;
        }
        Ok(pending)
    }

    async fn maintenance_grant_stands(&self, grant_id: &str) -> Result<bool> {
        Ok(self
            .database()
            .fetch_optional(
                "SELECT grant_id FROM maintenance_grants \
                 WHERE grant_id = ? AND revoked_at IS NULL",
                &args![grant_id],
            )
            .await?
            .is_some())
    }

    /// `false` for a request that does not exist or belongs to another
    /// apartment. A revocation the gateway answers with `ok: false` stays open
    /// and is handed out again. The first answer stays; `first` gets the tool that was asked
    /// for and returns what is stored, before the answer becomes visible to readers.
    pub async fn store_maintenance_result(
        &self,
        apartment: &str,
        request_id: &str,
        ok: bool,
        now: Micros,
        first: impl FnOnce(Option<MaintenanceTool>) -> Result<String>,
    ) -> Result<bool> {
        let mut tx = self.database().begin().await?;
        match lock_request(&mut tx, request_id).await? {
            Some((owner, answered, request)) if owner == apartment => {
                if !answered && (ok || request.revoke_grant_id.is_none()) {
                    let result_json = first(request.tool)?;
                    tx.execute(
                        "UPDATE maintenance_requests SET result_json = ?, result_at = ? \
                         WHERE request_id = ?",
                        &args![result_json, now, request_id],
                    )
                    .await?;
                    tx.commit().await?;
                }
                Ok(true)
            }
            _ => Ok(false),
        }
    }

    /// Closes an unanswered request: it is not delivered any more.
    pub async fn give_up_maintenance_request(&self, request_id: &str, now: Micros) -> Result<()> {
        self.database()
            .execute(
                "UPDATE maintenance_requests SET result_at = ? \
                 WHERE request_id = ? AND result_at IS NULL",
                &args![now, request_id],
            )
            .await?;
        Ok(())
    }

    pub async fn maintenance_result_json(&self, request_id: &str) -> Result<Option<String>> {
        match self
            .database()
            .fetch_optional(
                "SELECT result_json FROM maintenance_requests WHERE request_id = ?",
                &args![request_id],
            )
            .await?
        {
            Some(row) => row.opt_text(0),
            None => Ok(None),
        }
    }

    pub async fn insert_maintenance_token(
        &self,
        user_id: i64,
        token_hash: &str,
        created_at: Micros,
        expires_at: Micros,
    ) -> Result<TokenRow> {
        let mut tx = self.database().begin().await?;
        let row = tx
            .fetch_optional(
                "INSERT INTO maintenance_mcp_tokens (user_id, token_hash, created_at, \
                 expires_at) VALUES (?, ?, ?, ?) RETURNING id, created_at, expires_at",
                &args![user_id, token_hash, created_at, expires_at],
            )
            .await?
            .ok_or_else(|| DbError::other("insert returned no row"))?;
        let token = token_row(&row)?;
        tx.commit().await?;
        Ok(token)
    }

    /// The owner of a token that is neither revoked nor expired.
    pub async fn maintenance_token_user(
        &self,
        token_hash: &str,
        now: Micros,
    ) -> Result<Option<i64>> {
        let Some(row) = self
            .database()
            .fetch_optional(
                "SELECT user_id, expires_at, revoked_at FROM maintenance_mcp_tokens \
                 WHERE token_hash = ?",
                &args![token_hash],
            )
            .await?
        else {
            return Ok(None);
        };
        if row.opt_time(2)?.is_some() || row.time(1)? <= now {
            return Ok(None);
        }
        Ok(Some(row.int(0)?))
    }

    pub async fn maintenance_tokens(&self, user_id: i64, now: Micros) -> Result<Vec<TokenRow>> {
        let rows = self
            .database()
            .fetch_all(
                "SELECT id, created_at, expires_at FROM maintenance_mcp_tokens \
                 WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ? ORDER BY id",
                &args![user_id, now],
            )
            .await?;
        rows.iter().map(token_row).collect()
    }

    /// `false` for an unknown, foreign or already revoked token.
    pub async fn revoke_maintenance_token(
        &self,
        token_id: i64,
        user_id: i64,
        now: Micros,
    ) -> Result<bool> {
        let changed = self
            .database()
            .execute(
                "UPDATE maintenance_mcp_tokens SET revoked_at = ? \
                 WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                &args![now, token_id, user_id],
            )
            .await?;
        Ok(changed > 0)
    }

    pub async fn insert_maintenance_audit(&self, entry: NewAudit<'_>) -> Result<()> {
        self.database()
            .execute(
                INSERT_AUDIT,
                &args![
                    entry.at,
                    first_chars(entry.person, 255),
                    first_chars(entry.apartment_id, 128),
                    entry.grant_id,
                    first_chars(entry.tool, 32),
                    first_chars(entry.status, 32),
                    entry.command,
                    entry.exit_code,
                ],
            )
            .await?;
        Ok(())
    }

    /// Newest first.
    pub async fn maintenance_audit(
        &self,
        apartment: Option<&str>,
        limit: i64,
    ) -> Result<Vec<AuditRow>> {
        const SELECT: &str = "SELECT at, person, apartment_id, grant_id, tool, status, command, \
             exit_code FROM maintenance_audit";
        let rows = match apartment {
            None => {
                let sql = format!("{SELECT} ORDER BY id DESC LIMIT ?");
                self.database().fetch_all(&sql, &args![limit]).await?
            }
            Some(apartment) => {
                let sql = format!("{SELECT} WHERE apartment_id = ? ORDER BY id DESC LIMIT ?");
                self.database()
                    .fetch_all(&sql, &args![apartment, limit])
                    .await?
            }
        };
        rows.iter()
            .map(|row| {
                Ok(AuditRow {
                    at: row.time(0)?,
                    person: row.text(1)?,
                    apartment_id: row.text(2)?,
                    grant_id: row.opt_text(3)?,
                    tool: row.text(4)?,
                    status: row.text(5)?,
                    command: row.opt_text(6)?,
                    exit_code: row.opt_int(7)?,
                })
            })
            .collect()
    }
}
