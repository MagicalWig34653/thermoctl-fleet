//! What an account does with itself: logout, passkeys, profile, password,
//! authenticator app and logged-in devices.

use std::time::Duration;

use unicode_general_category::{GeneralCategory, get_general_category};

use super::*;
use crate::auth::{email, names, password, seal, totp, webauthn};

const FRESH_FOR: Duration = Duration::from_secs(5 * 60);
const CHALLENGE_LIFETIME: Duration = Duration::from_secs(120);
const MAX_PASSWORD: usize = 1024;
const MAX_CODE: usize = 12;
const MAX_ASSERTION: usize = 16384;
const PASSKEY_FAILED: &str = "Der Passkey konnte nicht bestätigt werden. Versuchen Sie es erneut.";
const CONFIRM_FIRST: &str =
    "Bestätigen Sie Ihre Identität, um die Sicherheitseinstellungen zu ändern.";
const NOT_SAVED: &str = "Der Passkey wurde nicht gespeichert. Versuchen Sie es noch einmal.";
const EXPIRED: &str = "Die Einrichtung ist abgelaufen. Starten Sie sie erneut.";

pub(super) async fn handle(
    handler: Handler,
    context: &Context,
    visitor: &Visitor,
) -> Result<Response, ApiError> {
    match handler {
        Handler::Logout => logout(context, visitor).await,
        Handler::PasskeyRegisterBegin => register_begin(context, visitor).await,
        Handler::PasskeyRegisterComplete => register_complete(context, visitor).await,
        Handler::PasskeyDelete => passkey_delete(context, visitor).await,
        Handler::Profile => profile(context, visitor).await,
        Handler::Reauth => reauth(context, visitor).await,
        Handler::ReauthPasskey => reauth_passkey(context, visitor).await,
        Handler::Password => change_password(context, visitor).await,
        Handler::TotpStart => totp_start(context, visitor).await,
        Handler::TotpConfirm => totp_confirm(context, visitor).await,
        Handler::TotpCancel => totp_cancel(context, visitor).await,
        Handler::RevokeDevices => revoke_devices(context, visitor).await,
        _ => Ok(api::empty(StatusCode::NOT_IMPLEMENTED)),
    }
}

fn back(notice: &str, section: &str) -> Response {
    see_other(&format!("/ui/account?saved={notice}#{section}"))
}

fn confirm_again() -> Response {
    see_other("/ui/account?confirm=1")
}

fn logged_out(location: &str) -> Response {
    let mut response = see_other(location);
    delete_cookie(&mut response, SESSION_COOKIE, "/ui");
    response
}

/// Whether the account proved itself within the last minutes.
fn recently_confirmed(visitor: &Visitor, now: Micros) -> bool {
    visitor
        .session
        .reauthenticated_at
        .is_some_and(|at| now.minus(FRESH_FOR) < at)
}

fn unix_seconds(now: Micros) -> i64 {
    now.0.div_euclid(1_000_000)
}

fn open_secret(context: &Context, visitor: &Visitor, sealed: &str) -> Option<String> {
    seal::open(
        &context.state.env,
        visitor.user.id.to_string().as_bytes(),
        sealed,
    )
}

/// Why a signed-in account's authenticator code does not count.
enum CodeProblem {
    Locked,
    Throttled,
    Unreadable,
    Wrong,
}

/// The one check of a signed-in account's authenticator code; `None` means
/// confirmed and consumed. `reserve`: take an attempt of the account's budget
/// for it; `false` where the caller already holds one.
async fn check_account_code(
    context: &Context,
    visitor: &Visitor,
    code: &str,
    reserve_one: bool,
) -> Result<Option<CodeProblem>, ApiError> {
    let now = context.now();
    // First: a successful code would lift a temporary lock.
    if is_locked(&visitor.user, now) {
        return Ok(Some(CodeProblem::Locked));
    }
    // Reserved before the code is checked, so that attempts sent at once are counted too.
    let key = confirmation_key(visitor);
    if reserve_one && !reserve(context, &key, context.state.config.ui.address).await? {
        return Ok(Some(CodeProblem::Throttled));
    }
    let Some(secret) = open_secret(context, visitor, &visitor.user.totp_secret) else {
        tracing::error!(
            user_id = visitor.user.id,
            "Could not decrypt a TOTP secret."
        );
        return Ok(Some(CodeProblem::Unreadable));
    };
    let step = totp::verify(
        &secret,
        names::strip(code),
        unix_seconds(now),
        visitor.user.last_totp_step,
    );
    let taken = match step {
        Some(step) => {
            let same = |stored: &str| {
                open_secret(context, visitor, stored).as_deref() == Some(secret.as_str())
            };
            context
                .state
                .store
                .record_totp_success(visitor.user.id, step, &visitor.user.totp_secret, same)
                .await?
        }
        None => false,
    };
    if !taken {
        // The account's lock as at the login: a stolen session cannot try
        // codes without limit.
        login::count_failure(context, &visitor.user).await?;
        return Ok(Some(CodeProblem::Wrong));
    }
    if reserve_one {
        context.state.store.release_login_attempt(&key).await?;
    }
    Ok(None)
}

/// What a locked account is told: until when. A lock by hand ends the session
/// before any form is read, so only a temporary one is ever named.
async fn lock_notice(context: &Context, user: &User) -> Result<String, ApiError> {
    const ZONE: &str = "FLEET_DISPLAY_TIMEZONE";
    let values = read_settings(
        &context.state.store,
        &context.state.env,
        &[(ZONE, "Europe/Berlin", false)],
    )
    .await
    .map_err(ApiError::internal)?;
    // Rounded up to the minute: at the named time the lock is over.
    let end = user
        .locked_until
        .map(|until| until.plus(Duration::from_secs(59)))
        .ok_or_else(|| ApiError::internal("no lock to name"))?;
    let text = values
        .get(ZONE)
        .and_then(|zone| end.local_text(zone))
        .or_else(|| end.berlin_text())
        .ok_or_else(|| ApiError::internal("time out of range"))?;
    Ok(format!(
        "Das Konto ist vorübergehend gesperrt. Versuchen Sie es nach {text} erneut."
    ))
}

async fn logout(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    context
        .state
        .store
        .delete_ui_session(&visitor.token_hash)
        .await?;
    Ok(logged_out("/ui/login"))
}

// --- Passkeys --------------------------------------------------------------------

async fn configured(context: &Context) -> Result<RelyingParty, ApiError> {
    context
        .relying_party()
        .await?
        .ok_or_else(|| ApiError::new(StatusCode::NOT_FOUND, "WebAuthn is not configured."))
}

async fn register_begin(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let party = configured(context).await?;
    let now = context.now();
    if !recently_confirmed(visitor, now) {
        match check_account_code(context, visitor, context.form.text("totp_code"), true).await? {
            None => {}
            Some(CodeProblem::Throttled) => {
                return Err(ApiError::new(
                    StatusCode::TOO_MANY_REQUESTS,
                    "Too many attempts.",
                ));
            }
            Some(_) => {
                return Err(ApiError::new(
                    StatusCode::FORBIDDEN,
                    "Re-authentication failed.",
                ));
            }
        }
    }
    let challenge = crypto::random_bytes::<64>().map_err(ApiError::internal)?;
    let id = context
        .state
        .store
        .create_challenge(
            "registration",
            Some(visitor.user.id),
            &challenge,
            &visitor.token_hash,
            now,
            CHALLENGE_LIFETIME,
        )
        .await?;
    let mut options =
        webauthn::registration_options(&party, visitor.user.id, &visitor.user.username, &challenge);
    options["fleetChallengeId"] = id.into();
    Ok(json(&options))
}

async fn register_complete(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let form = &context.form;
    let number = form.required("challenge_id")?;
    let answer = form.required("credential_json")?;
    let label = form.required("label")?;
    let party = configured(context).await?;
    let label: String = names::strip(label).chars().take(255).collect();
    let label = if label.is_empty() { "Passkey" } else { &label };
    let number: i64 = number
        .trim()
        .parse()
        .map_err(|_| ApiError::new(StatusCode::BAD_REQUEST, "Invalid challenge id."))?;
    let store = &context.state.store;
    let now = context.now();
    let registered = store
        .consume_challenge(number, "registration", &visitor.token_hash, now)
        .await?
        .and_then(|challenge| webauthn::verify_registration(&party, &challenge, answer));
    let Some(registered) = registered else {
        return Ok(refusal(
            &context.headers,
            StatusCode::BAD_REQUEST,
            NOT_SAVED,
            NOT_SAVED,
        ));
    };
    let credential = crate::store::Credential {
        id: registered.id,
        user_id: visitor.user.id,
        public_key: registered.public_key,
        sign_count: i64::from(registered.sign_count),
    };
    if !store
        .create_credential(&credential, label, &visitor.user.username, now)
        .await?
    {
        return Err(ApiError::internal("this passkey exists already"));
    }
    Ok(see_other("/ui/account/webauthn"))
}

/// `bytes.fromhex`: white space may stand between bytes, not inside one.
fn from_hex(text: &str) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    let mut digits = text.chars();
    while let Some(first) = digits.next() {
        if first.is_ascii_whitespace() || first == '\u{b}' {
            continue;
        }
        let byte = first.to_digit(16)? * 16 + digits.next()?.to_digit(16)?;
        out.push(u8::try_from(byte).ok()?);
    }
    Some(out)
}

async fn passkey_delete(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let id = from_hex(context.form.required("credential_id")?)
        .ok_or_else(|| ApiError::new(StatusCode::BAD_REQUEST, "Invalid credential id."))?;
    if !recently_confirmed(visitor, context.now()) {
        return Ok(see_other("/ui/account?confirm=1#sicherheit"));
    }
    context
        .state
        .store
        .delete_credential(&id, visitor.user.id, &visitor.user.username)
        .await?;
    Ok(back("passkey_removed", "passkeys"))
}

// --- Profile and identity --------------------------------------------------------

/// Python's `str.isprintable`.
fn is_printable(text: &str) -> bool {
    use GeneralCategory as C;
    text.chars().all(|c| {
        c == ' '
            || !matches!(
                get_general_category(c),
                C::Control
                    | C::Format
                    | C::Surrogate
                    | C::PrivateUse
                    | C::Unassigned
                    | C::LineSeparator
                    | C::ParagraphSeparator
                    | C::SpaceSeparator
            )
    })
}

async fn profile(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let display_name = names::strip(context.form.limited("display_name", 120)?);
    let address = names::strip(context.form.limited("email", 254)?);
    if (!address.is_empty() && !email::is_address(address)) || !is_printable(display_name) {
        return Ok(page(
            StatusCode::BAD_REQUEST,
            "Prüfen Sie den Anzeigenamen und die E-Mail-Adresse.",
        ));
    }
    context
        .state
        .store
        .update_ui_profile(visitor.user.id, display_name, address)
        .await?;
    Ok(back("profile", "profil"))
}

/// The second proof typed into a form, within its bounds.
struct Factor<'a> {
    password: &'a str,
    code: &'a str,
    assertion: &'a str,
    challenge: Option<i64>,
}

fn factor<'a>(form: &'a Form, password_field: &str) -> Result<Factor<'a>, ApiError> {
    Ok(Factor {
        password: form.limited(password_field, MAX_PASSWORD)?,
        code: form.limited("totp_code", MAX_CODE)?,
        assertion: form.limited("webauthn_assertion", MAX_ASSERTION)?,
        challenge: form.number("webauthn_challenge_id")?,
    })
}

async fn reserve(
    context: &Context,
    key: &str,
    limits: crate::store::ThrottleLimits,
) -> Result<bool, ApiError> {
    Ok(context
        .state
        .store
        .reserve_login_attempt(key, context.now(), limits)
        .await?)
}

async fn password_is_right(visitor: &Visitor, typed: &str) -> Result<bool, ApiError> {
    let stored = visitor.user.password_hash.clone();
    let typed = typed.to_owned();
    blocking(move || password::verify(&stored, &typed)).await
}

/// Whether the passkey answers this session's confirmation challenge.
async fn passkey_confirms(
    context: &Context,
    visitor: &Visitor,
    factor: &Factor<'_>,
) -> Result<bool, ApiError> {
    let (Some(challenge_id), Some(party)) = (factor.challenge, context.relying_party().await?)
    else {
        return Ok(false);
    };
    let store = &context.state.store;
    let now = context.now();
    let Some(challenge) = store
        .consume_challenge(challenge_id, "reauthentication", &visitor.token_hash, now)
        .await?
    else {
        return Ok(false);
    };
    let Some(id) = webauthn::credential_id(factor.assertion) else {
        return Ok(false);
    };
    let Some(credential) = store.credential(&id).await? else {
        return Ok(false);
    };
    if credential.user_id != visitor.user.id {
        return Ok(false);
    }
    let stored = u32::try_from(credential.sign_count).map_err(ApiError::internal)?;
    let count = webauthn::verify_assertion(
        &party,
        &challenge,
        &credential.public_key,
        stored,
        factor.assertion,
    )
    .filter(|&count| (count == 0 && stored == 0) || count > stored);
    let Some(count) = count else {
        return Ok(false);
    };
    Ok(store
        .update_sign_count(&credential.id, i64::from(count), now)
        .await?)
}

fn confirmation_key(visitor: &Visitor) -> String {
    format!("confirm:{}", visitor.user.id)
}

/// `Some(refusal)` unless the account proved itself just now.
async fn check_identity(
    context: &Context,
    visitor: &Visitor,
    factor: &Factor<'_>,
    require_password: bool,
) -> Result<Option<Response>, ApiError> {
    let refuse = |status, sentence: &str| Ok(Some(page(status, sentence)));
    let key = confirmation_key(visitor);
    if !reserve(context, &key, context.state.config.ui.address).await? {
        return refuse(
            StatusCode::TOO_MANY_REQUESTS,
            "Zu viele Versuche. Warten Sie kurz und versuchen Sie es erneut.",
        );
    }
    if (require_password || factor.assertion.is_empty())
        && !password_is_right(visitor, factor.password).await?
    {
        return refuse(
            StatusCode::BAD_REQUEST,
            if require_password {
                "Das bisherige Passwort stimmt nicht. Prüfen Sie Ihre Eingabe."
            } else {
                "Das Passwort stimmt nicht. Prüfen Sie Ihre Eingabe."
            },
        );
    }
    if factor.assertion.is_empty() {
        match check_account_code(context, visitor, factor.code, false).await? {
            None => {}
            Some(CodeProblem::Locked) => {
                let notice = lock_notice(context, &visitor.user).await?;
                return refuse(
                    StatusCode::FORBIDDEN,
                    &format!("{notice} Ihre Identität wurde nicht bestätigt."),
                );
            }
            Some(CodeProblem::Unreadable) => {
                return refuse(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "Die Authenticator-App konnte nicht geprüft werden.",
                );
            }
            // No attempt is taken here, so it is never throttled.
            Some(CodeProblem::Wrong | CodeProblem::Throttled) => {
                return refuse(
                    StatusCode::BAD_REQUEST,
                    "Der Code stimmt nicht oder wurde schon verwendet. Geben Sie einen neuen ein.",
                );
            }
        }
    } else if !passkey_confirms(context, visitor, factor).await? {
        return refuse(StatusCode::BAD_REQUEST, PASSKEY_FAILED);
    }
    context.state.store.release_login_attempt(&key).await?;
    Ok(None)
}

async fn reauth(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let factor = factor(&context.form, "password")?;
    if let Some(refusal) = check_identity(context, visitor, &factor, false).await? {
        return Ok(refusal);
    }
    let same = |stored: &str| {
        stored == visitor.user.totp_secret
            || open_secret(context, visitor, stored).is_some_and(|s| {
                open_secret(context, visitor, &visitor.user.totp_secret) == Some(s)
            })
    };
    let marked = context
        .state
        .store
        .mark_reauthenticated(visitor.user.id, visitor.session.id, context.now(), same)
        .await?;
    Ok(if marked {
        back("confirmed", "sicherheit")
    } else {
        confirm_again()
    })
}

async fn reauth_passkey(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let Some(party) = context.relying_party().await? else {
        return Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "Passkeys sind noch nicht eingerichtet.",
        ));
    };
    let key = format!("confirm-options:{}", visitor.user.id);
    if !reserve(context, &key, context.state.config.ui.passkey_options).await? {
        return Err(ApiError::new(
            StatusCode::TOO_MANY_REQUESTS,
            "Zu viele Anfragen.",
        ));
    }
    let store = &context.state.store;
    let allowed = store.credential_ids(visitor.user.id).await?;
    let challenge = crypto::random_bytes::<64>().map_err(ApiError::internal)?;
    let id = store
        .create_challenge(
            "reauthentication",
            Some(visitor.user.id),
            &challenge,
            &visitor.token_hash,
            context.now(),
            CHALLENGE_LIFETIME,
        )
        .await?;
    let mut options = webauthn::authentication_options(&party, &allowed, &challenge);
    options["fleetChallengeId"] = id.into();
    Ok(json(&options))
}

async fn change_password(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let form = &context.form;
    let factor = factor(form, "old_password")?;
    let new = form.limited("new_password", MAX_PASSWORD)?;
    let again = form.limited("new_password_again", MAX_PASSWORD)?;
    if new.chars().count() < password::MIN_PASSWORD_LENGTH || new != again {
        return Ok(page(
            StatusCode::BAD_REQUEST,
            &format!(
                "Beide Eingaben müssen übereinstimmen und mindestens {} Zeichen haben.",
                password::MIN_PASSWORD_LENGTH
            ),
        ));
    }
    if let Some(refusal) = check_identity(context, visitor, &factor, true).await? {
        return Ok(refusal);
    }
    let typed = new.to_owned();
    let hash = blocking(move || password::hash(&typed))
        .await?
        .ok_or_else(|| ApiError::internal("password hashing failed"))?;
    let changed = context
        .state
        .store
        .change_ui_password(
            visitor.user.id,
            visitor.session.id,
            &visitor.user.password_hash,
            &hash,
        )
        .await?;
    Ok(if changed {
        logged_out("/ui/login?changed=password")
    } else {
        page(
            StatusCode::CONFLICT,
            "Ihr Konto wurde zwischenzeitlich geändert. Laden Sie die Seite erneut.",
        )
    })
}

// --- Authenticator app -----------------------------------------------------------

/// A pending secret opens only for the session that asked for it.
fn pending_context(visitor: &Visitor) -> String {
    format!("fleet-totp-enrolment:{}", visitor.token_hash)
}

async fn totp_start(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let now = context.now();
    if !recently_confirmed(visitor, now) {
        return Ok(page(StatusCode::FORBIDDEN, CONFIRM_FIRST));
    }
    let secret = totp::new_secret().map_err(ApiError::internal)?;
    let Ok(sealed) = seal::seal(
        &context.state.env,
        pending_context(visitor).as_bytes(),
        &secret,
    ) else {
        return Ok(page(
            StatusCode::SERVICE_UNAVAILABLE,
            "Die Authenticator-App kann gerade nicht eingerichtet werden.",
        ));
    };
    let staged = context
        .state
        .store
        .stage_totp(
            visitor.user.id,
            visitor.session.id,
            Some(&sealed),
            now.minus(FRESH_FOR),
        )
        .await?;
    Ok(if staged {
        see_other("/ui/account#authenticator")
    } else {
        page(StatusCode::FORBIDDEN, CONFIRM_FIRST)
    })
}

async fn totp_confirm(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let code = context.form.required("totp_code")?;
    context.form.limited("totp_code", MAX_CODE)?;
    let now = context.now();
    if !recently_confirmed(visitor, now) {
        return Ok(page(StatusCode::FORBIDDEN, CONFIRM_FIRST));
    }
    let Some(pending) = visitor.session.pending_totp_secret.as_deref() else {
        return Ok(page(StatusCode::NOT_FOUND, EXPIRED));
    };
    let env = &context.state.env;
    let Some(secret) = seal::open(env, pending_context(visitor).as_bytes(), pending) else {
        return Ok(page(StatusCode::CONFLICT, EXPIRED));
    };
    let key = format!("totp-setup:{}", visitor.user.id);
    if !reserve(context, &key, context.state.config.ui.address).await? {
        return Ok(page(
            StatusCode::TOO_MANY_REQUESTS,
            "Zu viele Versuche. Versuchen Sie es später erneut.",
        ));
    }
    let Some(step) = totp::verify(&secret, code, unix_seconds(now), None) else {
        return Ok(page(
            StatusCode::BAD_REQUEST,
            "Der Code stimmt nicht. Geben Sie den Code aus dem neuen Eintrag ein.",
        ));
    };
    let sealed = seal::seal(env, visitor.user.id.to_string().as_bytes(), &secret)
        .map_err(ApiError::internal)?;
    let store = &context.state.store;
    let replaced = store
        .replace_totp(
            visitor.user.id,
            visitor.session.id,
            pending,
            now.minus(FRESH_FOR),
            &sealed,
            step,
        )
        .await?;
    if !replaced {
        return Ok(page(
            StatusCode::CONFLICT,
            "Die Einrichtung wurde zwischenzeitlich geändert. Starten Sie sie erneut.",
        ));
    }
    store.release_login_attempt(&key).await?;
    Ok(back("totp", "authenticator"))
}

async fn totp_cancel(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    context
        .state
        .store
        .stage_totp(
            visitor.user.id,
            visitor.session.id,
            None,
            context.now().minus(FRESH_FOR),
        )
        .await?;
    Ok(back("cancelled", "authenticator"))
}

// --- Devices ---------------------------------------------------------------------

async fn revoke_devices(context: &Context, visitor: &Visitor) -> Result<Response, ApiError> {
    let chosen = context.form.number("session_id")?;
    let store = &context.state.store;
    let Some(chosen) = chosen else {
        store
            .revoke_ui_sessions(visitor.user.id, visitor.session.id, true)
            .await?;
        return Ok(back("others", "geraete"));
    };
    let removed = store
        .revoke_ui_sessions(visitor.user.id, chosen, false)
        .await?;
    Ok(if removed == 0 {
        page(
            StatusCode::NOT_FOUND,
            "Dieses Gerät ist nicht mehr angemeldet.",
        )
    } else if chosen == visitor.session.id {
        logged_out("/ui/login")
    } else {
        back("device", "geraete")
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hex_is_read_like_bytes_fromhex() {
        assert_eq!(from_hex("0aFF"), Some(vec![10, 255]));
        assert_eq!(from_hex(" 0a \t ff "), Some(vec![10, 255]));
        for bad in ["0", "0 a", "zz", "0x0a", "ü0"] {
            assert_eq!(from_hex(bad), None, "{bad}");
        }
    }

    #[test]
    fn printable_is_as_python_reads_it() {
        for good in ["", "Anna Müller", "名前 ✓"] {
            assert!(is_printable(good), "{good}");
        }
        for bad in ["a\nb", "a\u{a0}b", "a\u{200b}b", "\u{e000}", "\u{378}"] {
            assert!(!is_printable(bad), "{bad:?}");
        }
    }
}
