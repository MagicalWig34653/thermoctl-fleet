//! Accounts, roles and invitations, for who may manage them.

use std::time::Duration;

use super::*;
use crate::auth::names;
use crate::store::AdminOutcome;

const INVITATION_LIFETIME: Duration = Duration::from_secs(24 * 60 * 60);
const SELF_REMOVAL: &str = "Sie können sich nicht selbst entfernen.";
const LAST_USER_MANAGER: &str =
    "Dies ist das letzte Konto mit der Berechtigung zur Benutzerverwaltung und bleibt erhalten.";
const UNKNOWN_USER: &str = "Das Konto existiert nicht.";
const UNKNOWN_ROLE: &str = "Die gewählte Rolle existiert nicht.";
const USERNAME_TAKEN: &str = "Benutzername ist bereits vergeben.";

fn message(outcome: AdminOutcome, role_edit: bool) -> Option<&'static str> {
    Some(match outcome {
        AdminOutcome::Ok => return None,
        AdminOutcome::UserNotFound => UNKNOWN_USER,
        AdminOutcome::RoleNotFound => UNKNOWN_ROLE,
        AdminOutcome::LastManager if role_edit => {
            "Diese Änderung würde dazu führen, dass niemand mehr Benutzer und Rollen verwalten \
             darf. Sie wurde nicht gespeichert."
        }
        AdminOutcome::LastManager => LAST_USER_MANAGER,
        AdminOutcome::RoleInUse => {
            "Diese Rolle ist noch einem Konto oder einer offenen Einladung zugewiesen und kann \
             nicht gelöscht werden."
        }
        AdminOutcome::NameTaken => "Eine Rolle mit diesem Namen gibt es bereits.",
        AdminOutcome::NameEmpty => "Der Name der Rolle darf nicht leer sein.",
        AdminOutcome::NameTooLong => "Der Name der Rolle ist zu lang (höchstens 100 Zeichen).",
        AdminOutcome::Busy => {
            "Bitte in einem Moment erneut versuchen. Die Datenbank ist gerade beschäftigt."
        }
    })
}

fn refused(outcome: AdminOutcome, sentence: &str) -> Response {
    let status = if outcome == AdminOutcome::Busy {
        StatusCode::SERVICE_UNAVAILABLE
    } else {
        StatusCode::BAD_REQUEST
    };
    page(status, sentence)
}

/// The answer to a change: onwards, or why not.
fn answer(outcome: AdminOutcome, onwards: &str) -> Response {
    match message(outcome, false) {
        None => see_other(onwards),
        Some(sentence) => refused(outcome, sentence),
    }
}

fn rejected(sentence: &str) -> Response {
    page(StatusCode::BAD_REQUEST, sentence)
}

/// Unknown names are dropped.
fn chosen(form: &Form) -> Permissions {
    let mut permissions = Permissions::default();
    for permission in form.all("permissions").filter_map(Permission::parse) {
        permissions.insert(permission);
    }
    permissions
}

fn role_field(form: &Form) -> Result<i64, ApiError> {
    id(form.required("role_id")?)
}

pub(super) async fn handle(
    handler: Handler,
    context: &Context,
    visitor: &Visitor,
) -> Result<Response, ApiError> {
    let store = &context.state.store;
    let form = &context.form;
    let missing_role = || ApiError::new(StatusCode::NOT_FOUND, "Rolle nicht gefunden.");
    Ok(match handler {
        Handler::RoleNew => {
            let outcome = store.create_role(form.text("name"), chosen(form)).await?;
            answer(outcome, "/ui/users")
        }
        Handler::RoleEditForm => {
            if !store.role_exists(id(context.param(0))?).await? {
                return Err(missing_role());
            }
            api::empty(StatusCode::NOT_IMPLEMENTED)
        }
        Handler::RoleEdit => {
            let role = id(context.param(0))?;
            let outcome = store
                .update_role(role, form.text("name"), chosen(form))
                .await?;
            if outcome == AdminOutcome::RoleNotFound {
                return Err(missing_role());
            }
            match message(outcome, true) {
                None => see_other("/ui/users"),
                Some(sentence) => refused(outcome, sentence),
            }
        }
        Handler::RoleDelete => {
            let outcome = store.delete_role(id(context.param(0))?).await?;
            answer(outcome, "/ui/users?rolle=geloescht")
        }
        Handler::Invite => invite(context, visitor).await?,
        Handler::InvitationRevoke => {
            if store.revoke_invitation(id(context.param(0))?).await? {
                see_other("/ui/users?done=invitation_revoked")
            } else {
                rejected("Diese Einladung gibt es nicht mehr oder sie wurde bereits verwendet.")
            }
        }
        Handler::UserRole => {
            let target = id(context.param(0))?;
            let role = role_field(form)?;
            if visitor.user.id == target {
                return Ok(rejected("Sie können Ihre eigene Rolle nicht ändern."));
            }
            if store.ui_user(target).await?.is_none() {
                return Ok(rejected(UNKNOWN_USER));
            }
            if !store.role_exists(role).await? {
                return Ok(rejected(UNKNOWN_ROLE));
            }
            let keeps = store
                .role_permissions(role)
                .await?
                .has(Permission::UsersManage);
            if !keeps && store.is_last_manager(target).await? {
                return Ok(rejected(LAST_USER_MANAGER));
            }
            let outcome = store.change_user_role(target, role).await?;
            answer(outcome, "/ui/users?rolle=geaendert")
        }
        Handler::UserLock | Handler::UserDelete => {
            let target = id(context.param(0))?;
            let lock = handler == Handler::UserLock;
            if visitor.user.id == target {
                return Ok(rejected(if lock {
                    "Sie können Ihr eigenes Konto nicht sperren."
                } else {
                    SELF_REMOVAL
                }));
            }
            if store.ui_user(target).await?.is_none() {
                return Ok(rejected(UNKNOWN_USER));
            }
            if store.is_last_manager(target).await? {
                return Ok(rejected(LAST_USER_MANAGER));
            }
            let (outcome, onwards) = if lock {
                (store.lock_user(target).await?, "/ui/users")
            } else {
                let outcome = store.remove_user(target).await?;
                (outcome, "/ui/users?done=account_deleted")
            };
            answer(outcome, onwards)
        }
        Handler::UserUnlock => {
            let target = id(context.param(0))?;
            if store.ui_user(target).await?.is_none() {
                return Ok(rejected(UNKNOWN_USER));
            }
            store.unlock_user(target).await?;
            see_other("/ui/users")
        }
        _ => api::empty(StatusCode::NOT_IMPLEMENTED),
    })
}

async fn invite(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let role = role_field(&context.form)?;
    let name = names::normalize_username(names::strip(context.form.text("username")));
    let store = &context.state.store;
    if name.is_empty() {
        return Ok(rejected("Der Benutzername darf nicht leer sein."));
    }
    if !store.role_exists(role).await? {
        return Ok(rejected(UNKNOWN_ROLE));
    }
    if store.ui_user_by_name(&name).await?.is_some() {
        return Ok(rejected(USERNAME_TAKEN));
    }
    let token = random_token()?;
    store
        .create_invitation(
            &name,
            role,
            &crypto::hash_token(&token),
            visitor.user.id,
            context.now(),
            INVITATION_LIFETIME,
        )
        .await?;

    const PUBLIC_URL: &str = "FLEET_PUBLIC_URL";
    let values = read_settings(store, &context.state.env, &[(PUBLIC_URL, "", false)])
        .await
        .map_err(ApiError::internal)?;
    let base = values.get(PUBLIC_URL).cloned().unwrap_or_else(|| {
        let host = context
            .headers
            .get(header::HOST)
            .and_then(|v| v.to_str().ok())
            .unwrap_or_default();
        format!("http://{host}/")
    });
    let link = format!("{}/ui/invite/{token}", base.trim_end_matches('/'));
    Ok(page(StatusCode::OK, &link))
}
