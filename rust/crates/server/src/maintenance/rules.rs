//! Who may ask for what: grants, their revocation and personal MCP tokens. One
//! implementation for the web pages and MCP; every check that depends on the
//! signed-in person reads it from [`Actor`].

use std::time::Duration;

use fleet_protocol::maintenance::{
    DEFAULT_GRANT_DURATION, MAINTENANCE_REQUEST_EXPIRY, MAX_FIX_GRANT_DURATION, MAX_GRANT_DURATION,
    MAX_SHELL_GRANT_DURATION, MCP_TOKEN_PREFIX, MaintenanceGrant, MaintenanceRequest,
    MaintenanceTool, SignedGrant, ToolClass,
};
use fleet_protocol::{DateTime, Validate};

use super::Actor;
use super::client::{SignError, SignerClient};
use super::py;
use crate::crypto;
use crate::db::DbError;
use crate::store::{GrantRow, NewAudit, NewGrant, Revocation, Store, TokenRow};
use crate::time::Micros;

pub const DEFAULT_TOKEN_DAYS: i64 = 30;
pub const MAX_TOKEN_DAYS: i64 = 90;
const MAX_REASON: usize = 500;

const SIGNER_MISSING: &str = "Der Signierdienst ist nicht eingerichtet. Ohne ihn wird keine \
Freigabe erteilt. Wer den Fleet-Server betreibt, richtet ihn ein. Die Schritte stehen im \
Betriebshandbuch unter „Signierdienst einrichten“.";

#[derive(Debug)]
pub enum RuleError {
    MissingPermission,
    SecondFactorRequired,
    /// Something the person has to correct; `field` names the form field.
    Refused {
        message: &'static str,
        field: Option<&'static str>,
    },
    Signer(SignError),
    /// A failure the caller must not describe to the person.
    Internal(String),
}

impl From<DbError> for RuleError {
    fn from(error: DbError) -> Self {
        Self::Internal(error.to_string())
    }
}

fn refused(message: &'static str, field: Option<&'static str>) -> RuleError {
    RuleError::Refused { message, field }
}

fn internal(message: &str) -> RuleError {
    RuleError::Internal(message.to_owned())
}

fn require_permission(actor: &Actor) -> Result<(), RuleError> {
    if actor.may_maintain() {
        Ok(())
    } else {
        Err(RuleError::MissingPermission)
    }
}

fn wire(time: Micros) -> Result<DateTime, RuleError> {
    time.wire().ok_or_else(|| internal("time out of range"))
}

fn random_id() -> Result<String, RuleError> {
    let mut bytes = crypto::random_bytes::<16>().map_err(|_| internal("no randomness"))?;
    // A version 4 UUID, as `uuid.uuid4().hex`.
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    Ok(crypto::hex(&bytes))
}

#[derive(Debug, Clone)]
pub struct ActiveGrant {
    pub grant_id: String,
    pub apartment_id: String,
    pub user_id: i64,
    pub username: String,
    pub reason: String,
    pub expires_at: Micros,
    pub signed: SignedGrant,
    pub classes: Vec<ToolClass>,
}

fn active(row: GrantRow) -> Result<ActiveGrant, DbError> {
    let classes = row
        .classes
        .split(',')
        .map(|name| {
            ToolClass::ALL
                .iter()
                .copied()
                .find(|class| class.as_str() == name)
                .ok_or_else(|| DbError::other("unknown tool class in the database"))
        })
        .collect::<Result<_, _>>()?;
    let signed = SignedGrant {
        payload: row.payload,
        signature: row.signature,
    };
    signed
        .validate()
        .map_err(|_| DbError::other("stored grant is invalid"))?;
    Ok(ActiveGrant {
        grant_id: row.grant_id,
        apartment_id: row.apartment_id,
        user_id: row.user_id,
        username: row.username,
        reason: row.reason,
        expires_at: row.expires_at,
        signed,
        classes,
    })
}

/// Grants that are neither revoked nor expired, oldest first.
pub async fn list_active_grants(
    store: &Store,
    now: Micros,
    user_id: Option<i64>,
) -> Result<Vec<ActiveGrant>, DbError> {
    let rows = store.active_maintenance_grants(now, user_id).await?;
    rows.into_iter().map(active).collect()
}

/// The person's own active grant for this gateway that covers the class: a
/// maintenance grant never opens the shell, a shell grant nothing else.
pub async fn active_grant(
    store: &Store,
    apartment: &str,
    user_id: i64,
    now: Micros,
    class: ToolClass,
) -> Result<Option<ActiveGrant>, DbError> {
    let grants = list_active_grants(store, now, Some(user_id)).await?;
    Ok(grants
        .into_iter()
        .find(|g| g.apartment_id == apartment && g.classes.contains(&class)))
}

pub struct GrantWish<'a> {
    pub apartment_id: &'a str,
    pub reason: &'a str,
    pub hours: f64,
    /// The restricted shell: a grant of its own, at most one hour.
    pub shell: bool,
    /// See, check and the control probe, at most one hour.
    pub probe: bool,
}

fn duration(wish: &GrantWish<'_>) -> Result<(Duration, Vec<ToolClass>), RuleError> {
    let (limit, message, classes) = if wish.shell {
        (
            MAX_SHELL_GRANT_DURATION,
            "Die Freigabe „Befehle ausführen“ dauert höchstens 1 Stunde.",
            vec![ToolClass::Shell],
        )
    } else if wish.probe {
        (
            MAX_FIX_GRANT_DURATION,
            "Eine Stellproben-Freigabe dauert höchstens 1 Stunde.",
            vec![ToolClass::See, ToolClass::Check, ToolClass::Fix],
        )
    } else {
        (
            MAX_GRANT_DURATION,
            "Eine Freigabe dauert höchstens 24 Stunden.",
            vec![ToolClass::See, ToolClass::Check],
        )
    };
    let too_long = || refused(message, Some("hours"));
    if !wish.hours.is_finite() {
        return Err(too_long());
    }
    let micros =
        py::hours_to_micros(wish.hours).ok_or_else(|| internal("duration out of range"))?;
    if micros <= 0 || micros > limit.as_micros() as i128 {
        return Err(too_long());
    }
    let micros = u64::try_from(micros).map_err(|_| too_long())?;
    Ok((Duration::from_micros(micros), classes))
}

fn same_grant(a: &MaintenanceGrant, b: &MaintenanceGrant) -> bool {
    a.grant_id == b.grant_id
        && a.apartment_id == b.apartment_id
        && a.classes == b.classes
        && a.person == b.person
        && a.reason == b.reason
        && a.not_before.instant() == b.not_before.instant()
        && a.expires_at.instant() == b.expires_at.instant()
}

/// Asks the signer for a grant and records it. Without a signature nothing is
/// written.
pub async fn create_grant(
    store: &Store,
    signer: &SignerClient,
    actor: &Actor,
    wish: GrantWish<'_>,
    now: Micros,
) -> Result<ActiveGrant, RuleError> {
    require_permission(actor)?;
    let reason = py::strip(wish.reason);
    if reason.is_empty() {
        return Err(refused("Bitte einen Grund angeben.", Some("reason")));
    }
    if wish.shell && wish.probe {
        return Err(refused(
            "„Befehle ausführen“ wird nur allein freigegeben.",
            None,
        ));
    }
    let (duration, classes) = duration(&wish)?;
    let out_of_operation = || {
        refused(
            "Unbekannte oder stillgelegte Basisstation.",
            Some("apartment_id"),
        )
    };
    let apartment = store.apartment(wish.apartment_id).await?;
    if apartment.is_none_or(|a| a.state == "retired") {
        return Err(out_of_operation());
    }
    let start = Micros(now.0 - now.0.rem_euclid(Micros::SECOND));
    let expires = start.plus(duration);
    let grant = MaintenanceGrant {
        grant_id: random_id()?,
        apartment_id: wish.apartment_id.to_owned(),
        classes,
        person: actor.username.clone(),
        reason: reason.chars().take(MAX_REASON).collect(),
        not_before: wire(start)?,
        expires_at: wire(expires)?,
    };
    grant
        .validate()
        .map_err(|error| RuleError::Internal(error.to_string()))?;
    // Last, so that the other refusals do not depend on the code.
    if !actor.second_factor_confirmed {
        return Err(RuleError::SecondFactorRequired);
    }
    let signed = signer.sign(&grant).await.map_err(RuleError::Signer)?;
    let returned = signed
        .grant()
        .map_err(|_| internal("signer returned an invalid grant"))?;
    if !same_grant(&returned, &grant) {
        tracing::error!("Maintenance signer returned a different grant");
        return Err(RuleError::Signer(SignError::Unavailable));
    }
    let joined = grant
        .classes
        .iter()
        .map(|c| c.as_str())
        .collect::<Vec<_>>()
        .join(",");
    // Checks the apartment again: signing takes a while.
    let stored = store
        .insert_maintenance_grant(NewGrant {
            grant_id: &grant.grant_id,
            apartment_id: &grant.apartment_id,
            user_id: actor.user_id,
            username: &actor.username,
            reason: &grant.reason,
            classes: &joined,
            created_at: start,
            expires_at: expires,
            payload: &signed.payload,
            signature: &signed.signature,
        })
        .await?;
    if !stored {
        return Err(out_of_operation());
    }
    audit(
        store,
        NewAudit {
            person: &actor.username,
            apartment_id: &grant.apartment_id,
            grant_id: Some(&grant.grant_id),
            tool: "grant",
            status: "created",
            at: now,
            command: None,
            exit_code: None,
        },
    )
    .await?;
    Ok(ActiveGrant {
        grant_id: grant.grant_id,
        apartment_id: grant.apartment_id,
        user_id: actor.user_id,
        username: actor.username.clone(),
        reason: grant.reason,
        expires_at: expires,
        signed,
        classes: grant.classes,
    })
}

pub async fn audit(store: &Store, entry: NewAudit<'_>) -> Result<(), DbError> {
    store.insert_maintenance_audit(entry).await
}

/// The grant form as the web page sends it.
pub struct GrantForm<'a> {
    pub apartment_id: &'a str,
    pub reason: &'a str,
    pub hours: &'a str,
    pub kind: &'a str,
}

/// What the page shows instead of a new grant.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FormRefusal {
    pub status: u16,
    pub message: String,
    pub field: Option<&'static str>,
}

impl FormRefusal {
    fn new(status: u16, message: &str) -> Self {
        Self {
            status,
            message: message.to_owned(),
            field: None,
        }
    }
}

/// `POST /ui/maintenance/grants` without the page around it.
pub async fn issue_from_form(
    store: &Store,
    signer: Option<&SignerClient>,
    actor: &Actor,
    form: GrantForm<'_>,
    now: Micros,
) -> Result<ActiveGrant, FormRefusal> {
    let forbidden = || FormRefusal::new(403, "Missing permission.");
    if !actor.may_maintain() {
        return Err(forbidden());
    }
    // First: no correction of the form would help without the signer.
    let Some(signer) = signer else {
        return Err(FormRefusal::new(503, SIGNER_MISSING));
    };
    let (shell, probe, default) = match form.kind {
        "maintenance" => (false, false, DEFAULT_GRANT_DURATION),
        "probe" => (false, true, MAX_FIX_GRANT_DURATION),
        "shell" => (true, false, MAX_SHELL_GRANT_DURATION),
        _ => return Err(FormRefusal::new(400, "Unbekannte Art der Freigabe.")),
    };
    let hours = if py::strip(form.hours).is_empty() {
        default.as_secs_f64() / 3600.0
    } else {
        py::float(&form.hours.replace(',', ".")).ok_or(FormRefusal {
            field: Some("hours"),
            ..FormRefusal::new(
                400,
                "Bitte die Dauer als Zahl in Stunden angeben, z. B. 1 oder 0,5.",
            )
        })?
    };
    let wish = GrantWish {
        apartment_id: form.apartment_id,
        reason: form.reason,
        hours,
        shell,
        probe,
    };
    create_grant(store, signer, actor, wish, now)
        .await
        .map_err(|error| match error {
            RuleError::MissingPermission => forbidden(),
            RuleError::SecondFactorRequired => FormRefusal {
                field: Some("totp_code"),
                ..FormRefusal::new(
                    400,
                    "Der Code stimmt nicht oder wurde schon verwendet. Geben Sie einen neuen ein.",
                )
            },
            RuleError::Refused { message, field } => FormRefusal {
                field,
                ..FormRefusal::new(400, message)
            },
            RuleError::Signer(SignError::Refused) => FormRefusal::new(
                429,
                &format!(
                    "Der Signierdienst hat abgelehnt: In der letzten Stunde wurden schon so \
                     viele {} erteilt, wie er zulässt. Später erneut versuchen.",
                    if probe {
                        "Stellproben-Freigaben"
                    } else {
                        "Freigaben für „Befehle ausführen“"
                    }
                ),
            ),
            RuleError::Signer(SignError::Unavailable) => FormRefusal::new(
                503,
                "Der Signierdienst ist nicht erreichbar. Keine Freigabe erteilt.",
            ),
            RuleError::Internal(cause) => {
                tracing::error!(cause, "Issuing a maintenance grant failed");
                FormRefusal::new(500, "Internal Server Error")
            }
        })
}

/// What one tool call asks of the gateway.
pub struct ToolCall<'a> {
    pub tool: MaintenanceTool,
    pub lines: Option<u16>,
    pub command: Option<&'a str>,
    pub output: Option<u32>,
}

/// Queues a call under a grant; returns the request id.
pub(super) async fn enqueue_call(
    store: &Store,
    grant: &ActiveGrant,
    call: ToolCall<'_>,
    now: Micros,
) -> Result<String, RuleError> {
    let expires = now.plus(MAINTENANCE_REQUEST_EXPIRY);
    let request = MaintenanceRequest {
        request_id: random_id()?,
        expires_at: wire(expires)?,
        tool: Some(call.tool),
        grant: Some(grant.signed.clone()),
        lines: call.lines,
        revoke_grant_id: None,
        command: call.command.map(str::to_owned),
        output: call.output,
    };
    let body =
        serde_json::to_string(&request).map_err(|error| RuleError::Internal(error.to_string()))?;
    store
        .insert_maintenance_request(
            &request.request_id,
            &grant.apartment_id,
            &body,
            now,
            expires,
        )
        .await?;
    Ok(request.request_id)
}

/// Ends a grant early and queues the revocation for the gateway. `false` for an
/// unknown or already revoked grant.
pub async fn revoke_grant(
    store: &Store,
    actor: &Actor,
    grant_id: &str,
    now: Micros,
) -> Result<bool, RuleError> {
    require_permission(actor)?;
    revoke(store, grant_id, &actor.username, now).await
}

/// The request that tells the gateway about a revocation: its id, body and end.
pub(crate) fn revocation_request(
    grant_id: &str,
    now: Micros,
) -> Result<(String, String, Micros), RuleError> {
    // Deliverable for as long as the grant could have been used.
    let expires = now.plus(MAX_GRANT_DURATION);
    let request = MaintenanceRequest {
        request_id: random_id()?,
        expires_at: wire(expires)?,
        tool: None,
        grant: None,
        lines: None,
        revoke_grant_id: Some(grant_id.to_owned()),
        command: None,
        output: None,
    };
    let body =
        serde_json::to_string(&request).map_err(|error| RuleError::Internal(error.to_string()))?;
    Ok((request.request_id, body, expires))
}

/// The revocation, the request that tells the gateway and the audit row, all or
/// nothing.
async fn revoke(
    store: &Store,
    grant_id: &str,
    revoked_by: &str,
    now: Micros,
) -> Result<bool, RuleError> {
    let (request_id, body, expires) = revocation_request(grant_id, now)?;
    let revocation = Revocation {
        grant_id,
        revoked_by,
        at: now,
        request_id: &request_id,
        body: &body,
        expires_at: expires,
    };
    Ok(store.revoke_maintenance_grant(revocation).await?)
}

/// Removes the account's MCP tokens and revokes its running grants. Account
/// management does the same inside its own transaction.
pub async fn end_access_of_user(store: &Store, user_id: i64, now: Micros) -> Result<(), RuleError> {
    Ok(store.end_maintenance_access(user_id, now).await?)
}

/// A personal MCP token; the first value is shown once and only its hash is
/// stored. Needs a second factor confirmed just now.
pub async fn create_token(
    store: &Store,
    actor: &Actor,
    now: Micros,
    days: i64,
) -> Result<(String, TokenRow), RuleError> {
    require_permission(actor)?;
    if !actor.second_factor_confirmed {
        return Err(RuleError::SecondFactorRequired);
    }
    if !(1..=MAX_TOKEN_DAYS).contains(&days) {
        return Err(refused("Laufzeit 1 bis 90 Tage.", None));
    }
    let random = crypto::token_urlsafe::<32>().map_err(|_| internal("no randomness"))?;
    let raw = format!("{MCP_TOKEN_PREFIX}{random}");
    let lifetime = Duration::from_secs(days.unsigned_abs() * 86_400);
    let info = store
        .insert_maintenance_token(
            actor.user_id,
            &crypto::hash_token(&raw),
            now,
            now.plus(lifetime),
        )
        .await?;
    Ok((raw, info))
}

/// The user id behind a personal MCP token that is still valid. Lock and
/// permission of that user are the caller's next question.
pub async fn user_for_token(store: &Store, raw: &str, now: Micros) -> Result<Option<i64>, DbError> {
    if !raw.starts_with(MCP_TOKEN_PREFIX) {
        return Ok(None);
    }
    store
        .maintenance_token_user(&crypto::hash_token(raw), now)
        .await
}

/// Only the person's own tokens; `false` for any other.
pub async fn revoke_token(
    store: &Store,
    actor: &Actor,
    token_id: i64,
    now: Micros,
) -> Result<bool, RuleError> {
    require_permission(actor)?;
    Ok(store
        .revoke_maintenance_token(token_id, actor.user_id, now)
        .await?)
}
