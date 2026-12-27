//! What is reachable without a session: the login and the invitation link.

use hmac::{Hmac, Mac};
use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, utf8_percent_encode};
use sha2::Sha256;

use super::*;
use crate::api::client_ip;
use crate::auth::{names, password, seal, totp, webauthn};
use crate::config::networks;
use crate::notify;
use crate::store::{Credential, Invitation, NewSession};

const FAILED: &str =
    "Anmeldung fehlgeschlagen. Bitte Benutzername, Passwort und Bestätigungscode prüfen.";
const PASSKEY_FAILED: &str = "Anmeldung fehlgeschlagen. Dieser Passkey wurde nicht erkannt.";
const PRE_CSRF_LIFETIME: u64 = 300;
const INVITE_CSRF_LIFETIME: u64 = 900;
const INVITE_PATH: &str = "/ui/invite";
const CHALLENGE_LIFETIME: std::time::Duration = std::time::Duration::from_secs(120);
const TRUSTED_PROXIES: &str = "FLEET_UI_TRUSTED_PROXIES";
/// What Starlette leaves as it is in the address of a redirect.
const LOCATION: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'_')
    .remove(b'.')
    .remove(b'-')
    .remove(b'~')
    .remove(b':')
    .remove(b'/')
    .remove(b'%')
    .remove(b'#')
    .remove(b'?')
    .remove(b'=')
    .remove(b'@')
    .remove(b'[')
    .remove(b']')
    .remove(b'!')
    .remove(b'$')
    .remove(b'&')
    .remove(b'\'')
    .remove(b'(')
    .remove(b')')
    .remove(b'*')
    .remove(b'+')
    .remove(b',')
    .remove(b';');

pub(super) async fn handle(handler: Handler, context: &Context) -> Result<Response, ApiError> {
    match handler {
        Handler::LoginForm => form_page(StatusCode::OK, ""),
        Handler::LoginWebauthnBegin => begin(context, "authentication").await,
        Handler::LoginPasskeyBegin => begin(context, "passkey-login").await,
        Handler::LoginPasskeySubmit => passkey_submit(context).await,
        Handler::LoginSubmit => submit(context).await,
        Handler::InviteForm => invite_form(context).await,
        Handler::InviteSubmit => invite_submit(context).await,
        // The table opens nothing else to a visitor without a session.
        _ => Err(ApiError::new(StatusCode::NOT_FOUND, "Not Found")),
    }
}

/// The login page with a new anti-forgery pair.
fn form_page(status: StatusCode, sentence: &str) -> Result<Response, ApiError> {
    let token = random_token()?;
    let mut response = html(
        status,
        format!(
            "<!doctype html>\n<p>{}</p>\n<input type=\"hidden\" name=\"pre_csrf\" value=\"{token}\">\n",
            escape(sentence)
        ),
    );
    set_cookie(
        &mut response,
        PRE_CSRF_COOKIE,
        &token,
        PRE_CSRF_LIFETIME,
        "/ui/login",
    );
    Ok(response)
}

/// One answer for every reason a login is refused.
fn failure() -> Result<Response, ApiError> {
    form_page(StatusCode::UNAUTHORIZED, FAILED)
}

fn check_pre_csrf(context: &Context, presented: &str) -> Result<(), ApiError> {
    check_csrf(cookie(&context.headers, PRE_CSRF_COOKIE), Some(presented))
}

/// The client's address, behind the proxies named in the environment or,
/// else, in the settings.
async fn address(context: &Context) -> Result<String, ApiError> {
    let values = read_settings(
        &context.state.store,
        &context.state.env,
        &[(TRUSTED_PROXIES, "", false)],
    )
    .await
    .map_err(ApiError::internal)?;
    let trusted = networks(values.get(TRUSTED_PROXIES).map_or("", String::as_str));
    Ok(client_ip(&trusted, &context.headers, context.peer))
}

/// The same, as the passkey button of the login page is told.
fn passkey_failure() -> Result<Response, ApiError> {
    form_page(StatusCode::UNAUTHORIZED, PASSKEY_FAILED)
}

/// Challenge options before anybody is known: they name no passkey and are
/// the same for everybody.
async fn begin(context: &Context, purpose: &str) -> Result<Response, ApiError> {
    let pre_csrf = context.form.required("pre_csrf")?;
    check_pre_csrf(context, pre_csrf)?;
    let Some(party) = context.relying_party().await? else {
        return Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "WebAuthn is not configured.",
        ));
    };
    let now = context.now();
    let key = format!("webauthn-begin:{}", address(context).await?);
    let store = &context.state.store;
    if !store
        .reserve_login_attempt(&key, now, context.state.config.ui.passkey_options)
        .await?
    {
        return Err(ApiError::new(
            StatusCode::TOO_MANY_REQUESTS,
            "Too many requests.",
        ));
    }
    let challenge = crypto::random_bytes::<64>().map_err(ApiError::internal)?;
    let id = store
        .create_challenge(purpose, None, &challenge, pre_csrf, now, CHALLENGE_LIFETIME)
        .await?;
    let mut options = webauthn::authentication_options(&party, &[], &challenge);
    options["fleetChallengeId"] = id.into();
    Ok(json(&options))
}

/// What an assertion proved about the passkey it names.
enum Assertion {
    /// Nothing that concerns an account.
    Unusable,
    /// The passkey is known, the proof is not good.
    Refused(Credential),
    Proven(Credential, u32),
}

/// Checks a signed answer to the challenge `id`. `owner` must accept the
/// passkey before anything about it is verified.
async fn assertion(
    context: &Context,
    purpose: &str,
    pre_csrf: &str,
    challenge_id: i64,
    answer: &str,
    owner: impl Fn(&Credential) -> bool,
) -> Result<Assertion, ApiError> {
    let store = &context.state.store;
    let Some(challenge) = store
        .consume_challenge(challenge_id, purpose, pre_csrf, context.now())
        .await?
    else {
        return Ok(Assertion::Unusable);
    };
    let Some(id) = webauthn::credential_id(answer) else {
        return Ok(Assertion::Unusable);
    };
    let Some(credential) = store.credential(&id).await? else {
        return Ok(Assertion::Unusable);
    };
    if !owner(&credential) {
        return Ok(Assertion::Unusable);
    }
    verified(context, credential, &challenge, answer).await
}

async fn verified(
    context: &Context,
    credential: Credential,
    challenge: &[u8],
    answer: &str,
) -> Result<Assertion, ApiError> {
    let Some(presented) = webauthn::presented_count(answer) else {
        return Ok(Assertion::Unusable);
    };
    let stored = u32::try_from(credential.sign_count).map_err(ApiError::internal)?;
    // Once a passkey has counted, every answer must count further.
    if (presented != 0 || stored != 0) && presented <= stored {
        tracing::warn!(
            user_id = credential.user_id,
            "WebAuthn sign-count regression -- possible cloned authenticator, login refused."
        );
        return Ok(Assertion::Refused(credential));
    }
    let party = context.relying_party().await?;
    let count = party.and_then(|party| {
        webauthn::verify_assertion(&party, challenge, &credential.public_key, stored, answer)
    });
    Ok(match count {
        Some(count) => Assertion::Proven(credential, count),
        None => Assertion::Refused(credential),
    })
}

pub(super) async fn count_failure(context: &Context, user: &User) -> Result<(), ApiError> {
    let ui = &context.state.config.ui;
    let now = context.now();
    let locked_now = context
        .state
        .store
        .record_login_failure(
            user.id,
            now,
            ui.lockout_threshold,
            ui.lockout_window,
            ui.lockout_duration,
        )
        .await?;
    if locked_now {
        announce_lock(context.state.clone(), user.username.clone(), now);
    }
    Ok(())
}

/// Off the request: a slow channel must not slow the answer.
fn announce_lock(state: AppState, username: String, now: Micros) {
    tokio::spawn(async move {
        let notifiers = match notify::configured(&state.store, &state.env, false).await {
            Ok(notifiers) => notifiers,
            Err(error) => {
                tracing::error!("Account lock not announced: {error}");
                return;
            }
        };
        let sent = tokio::task::spawn_blocking(move || {
            let subject = format!("[thermoctl-fleet] UI account locked: {username}");
            let at = now.isoformat_utc();
            let payload = [
                ("alarm_kind", "ui_account_locked"),
                ("username", username.as_str()),
                ("locked_at", at.as_str()),
            ];
            for notifier in notifiers {
                if let Err(error) = notifier.notify_raw(&subject, &payload) {
                    tracing::error!("Notifier failed for a UI account lock: {error}");
                }
            }
        })
        .await;
        if sent.is_err() {
            tracing::error!("Announcing a UI account lock did not finish.");
        }
    });
}

/// Stores the new signature counter and resets the failures; a lost race for
/// either counts as a failure.
async fn finish_passkey(
    context: &Context,
    user: &User,
    credential: &Credential,
    count: u32,
) -> Result<bool, ApiError> {
    let store = &context.state.store;
    let done = store
        .update_sign_count(&credential.id, i64::from(count), context.now())
        .await?
        && store.record_passkey_success(user.id).await?;
    if !done {
        count_failure(context, user).await?;
    }
    Ok(done)
}

/// Ends every successful login.
async fn start_session(context: &Context, user: &User) -> Result<Response, ApiError> {
    let token = random_token()?;
    let csrf = random_token()?;
    let lifetime = context.state.config.ui.session_lifetime;
    let agent: Option<String> = context
        .headers
        .get(header::USER_AGENT)
        .map(|v| {
            // As Starlette reads header bytes.
            v.as_bytes()
                .iter()
                .take(255)
                .map(|&b| char::from(b))
                .collect()
        })
        .filter(|a: &String| !a.is_empty());
    let env = &context.state.env;
    let secret = |sealed: &str| seal::open(env, user.id.to_string().as_bytes(), sealed);
    // A key rotation may have sealed the same secret anew meanwhile.
    let same = |stored: &str| {
        stored == user.totp_secret
            || secret(stored).is_some_and(|now| secret(&user.totp_secret) == Some(now))
    };
    let created = context
        .state
        .store
        .create_ui_session(
            NewSession {
                user_id: user.id,
                token_hash: &crypto::hash_token(&token),
                csrf_token: &csrf,
                now: context.now(),
                lifetime,
                user_agent: agent.as_deref(),
            },
            &user.password_hash,
            same,
        )
        .await?;
    if !created {
        return failure();
    }
    let target = cookie(&context.headers, RETURN_TO_COOKIE)
        .filter(|path| path.starts_with(RETURN_TO_PREFIX))
        .unwrap_or("/ui/");
    let mut response = see_other(&utf8_percent_encode(target, LOCATION).to_string());
    delete_cookie(&mut response, RETURN_TO_COOKIE, RETURN_TO_PATH);
    set_cookie(
        &mut response,
        SESSION_COOKIE,
        &token,
        lifetime.as_secs(),
        "/ui",
    );
    delete_cookie(&mut response, PRE_CSRF_COOKIE, "/ui/login");
    Ok(response)
}

async fn passkey_submit(context: &Context) -> Result<Response, ApiError> {
    let form = &context.form;
    let pre_csrf = form.required("pre_csrf")?;
    check_pre_csrf(context, pre_csrf)?;
    let address = address(context).await?;
    let store = &context.state.store;
    let limits = context.state.config.ui.address;
    if !store
        .reserve_login_attempt(&address, context.now(), limits)
        .await?
    {
        return passkey_failure();
    }
    let answer = form.text("webauthn_assertion");
    let number = form.text("webauthn_challenge_id");
    let is_number =
        !number.is_empty() && number.len() <= 18 && number.bytes().all(|b| b.is_ascii_digit());
    let Some(challenge_id) = is_number.then(|| number.parse().ok()).flatten() else {
        return passkey_failure();
    };
    if answer.is_empty() || context.relying_party().await?.is_none() {
        return passkey_failure();
    }

    let Some(challenge) = store
        .consume_challenge(challenge_id, "passkey-login", pre_csrf, context.now())
        .await?
    else {
        return passkey_failure();
    };
    let (Some(id), Some(handle)) = (
        webauthn::credential_id(answer),
        webauthn::user_handle(answer),
    ) else {
        return passkey_failure();
    };
    let Some(credential) = store.credential(&id).await? else {
        return passkey_failure();
    };
    let owner = credential.user_id.to_string();
    if handle != owner.as_bytes() {
        return passkey_failure();
    }
    let proof = verified(context, credential, &challenge, answer).await?;
    let (credential, count) = match proof {
        Assertion::Unusable => return passkey_failure(),
        Assertion::Refused(credential) => (credential, None),
        Assertion::Proven(credential, count) => (credential, Some(count)),
    };
    let Some(user) = store.ui_user(credential.user_id).await? else {
        return passkey_failure();
    };
    let Some(count) = count.filter(|_| !is_locked(&user, context.now())) else {
        count_failure(context, &user).await?;
        return passkey_failure();
    };
    if !finish_passkey(context, &user, &credential, count).await? {
        return passkey_failure();
    }
    store.release_login_attempt(&address).await?;
    start_session(context, &user).await
}

/// A name that does not exist costs as much as one that does.
async fn password_is_right(
    context: &Context,
    user: Option<&User>,
    typed: &str,
) -> Result<bool, ApiError> {
    let known = user.is_some();
    let stored = user.map_or(&context.state.unknown_name_hash, |u| &u.password_hash);
    let (stored, typed) = (stored.clone(), typed.to_owned());
    let right = blocking(move || password::verify(&stored, &typed)).await?;
    Ok(known && right)
}

async fn submit(context: &Context) -> Result<Response, ApiError> {
    let form = &context.form;
    let username = form.required("username")?;
    let pre_csrf = form.required("pre_csrf")?;
    check_pre_csrf(context, pre_csrf)?;
    let address = address(context).await?;
    let store = &context.state.store;
    let limits = context.state.config.ui.address;
    if !store
        .reserve_login_attempt(&address, context.now(), limits)
        .await?
    {
        return failure();
    }
    // A passkey as second factor replaces the code; the code is then ignored.
    let passkey = match form.optional("webauthn_assertion") {
        None => None,
        Some(answer) => {
            let id = form
                .optional("webauthn_challenge_id")
                .and_then(|v| v.trim().parse::<i64>().ok());
            match id {
                Some(id) => Some((answer, id)),
                None => return failure(),
            }
        }
    };

    let user = store
        .ui_user_by_name(&names::normalize_username(username))
        .await?;
    let locked = user.as_ref().is_some_and(|u| is_locked(u, context.now()));
    let right = password_is_right(context, user.as_ref(), form.text("password")).await?;
    let Some(user) = user else {
        return failure();
    };
    if !right || locked {
        count_failure(context, &user).await?;
        return failure();
    }

    match passkey {
        Some((answer, challenge_id)) => {
            let proof = assertion(
                context,
                "authentication",
                pre_csrf,
                challenge_id,
                answer,
                |credential| credential.user_id == user.id,
            )
            .await?;
            let Assertion::Proven(credential, count) = proof else {
                count_failure(context, &user).await?;
                return failure();
            };
            if !finish_passkey(context, &user, &credential, count).await? {
                return failure();
            }
        }
        None => {
            let env = &context.state.env;
            let context_id = user.id.to_string();
            let Some(secret) = seal::open(env, context_id.as_bytes(), &user.totp_secret) else {
                tracing::error!(
                    user_id = user.id,
                    "Could not decrypt a TOTP secret -- treating as a failed login."
                );
                count_failure(context, &user).await?;
                return failure();
            };
            let step = totp::verify(
                &secret,
                form.text("totp_code"),
                context.now().0.div_euclid(1_000_000),
                user.last_totp_step,
            );
            let taken = match step {
                Some(step) => {
                    let same = |stored: &str| {
                        seal::open(env, context_id.as_bytes(), stored).as_ref() == Some(&secret)
                    };
                    store
                        .record_totp_success(user.id, step, &user.totp_secret, same)
                        .await?
                }
                None => false,
            };
            if !taken {
                count_failure(context, &user).await?;
                return failure();
            }
        }
    }
    store.release_login_attempt(&address).await?;
    start_session(context, &user).await
}

// --- Invitations -----------------------------------------------------------------

/// Binds the secret the server offered to one invitation link, so that the
/// form cannot bring its own. Keyed apart from the encryption.
fn invitation_signature(context: &Context, token: &str, secret: &str) -> Result<String, ApiError> {
    let key = crate::settings::load_key(&context.state.env, crate::settings::TOTP_KEY_ENV)
        .map_err(ApiError::internal)?;
    let mac = |key: &[u8], message: &[u8]| -> Result<Vec<u8>, ApiError> {
        let mut mac = Hmac::<Sha256>::new_from_slice(key).map_err(ApiError::internal)?;
        mac.update(message);
        Ok(mac.finalize().into_bytes().to_vec())
    };
    let subkey = mac(&key, b"invite-hmac-v1")?;
    Ok(crypto::hex(&mac(
        &subkey,
        format!("{token}:{secret}").as_bytes(),
    )?))
}

fn environment_address(context: &Context) -> String {
    let trusted = networks(context.state.env.get(TRUSTED_PROXIES).unwrap_or_default());
    client_ip(&trusted, &context.headers, context.peer)
}

/// The one answer for unknown, expired, used and throttled links.
fn dead_link() -> Response {
    let mut response = page(
        StatusCode::NOT_FOUND,
        "Dieser Einladungslink ist nicht mehr gültig.",
    );
    delete_cookie(&mut response, PRE_CSRF_COOKIE, INVITE_PATH);
    response
}

async fn open_invitation(context: &Context, token: &str) -> Result<Option<Invitation>, ApiError> {
    let found = context
        .state
        .store
        .invitation(&crypto::hash_token(token))
        .await?;
    let now = context.now();
    Ok(found.filter(|i| !i.used && i.expires_at >= now))
}

fn invite_page(
    context: &Context,
    status: StatusCode,
    token: &str,
    username: &str,
    secret: &str,
    sentence: &str,
) -> Result<Response, ApiError> {
    let csrf = random_token()?;
    let signature = invitation_signature(context, token, secret)?;
    let uri = totp::provisioning_uri(username, secret);
    let mut response = html(
        status,
        format!(
            "<!doctype html>\n<p>{}</p>\n<p>{}</p>\n<p>{}</p>\n\
             <input type=\"hidden\" name=\"pre_csrf\" value=\"{csrf}\">\n\
             <input type=\"hidden\" name=\"totp_secret\" value=\"{}\">\n\
             <input type=\"hidden\" name=\"totp_signature\" value=\"{signature}\">\n",
            escape(sentence),
            escape(username),
            escape(&uri),
            escape(secret),
        ),
    );
    set_cookie(
        &mut response,
        PRE_CSRF_COOKIE,
        &csrf,
        INVITE_CSRF_LIFETIME,
        INVITE_PATH,
    );
    Ok(response)
}

fn new_secret() -> Result<String, ApiError> {
    totp::new_secret().map_err(ApiError::internal)
}

/// Its own counter, so that guessing links does not lock the login.
async fn reserve_invite(context: &Context, key: &str) -> Result<bool, ApiError> {
    Ok(context
        .state
        .store
        .reserve_login_attempt(key, context.now(), context.state.config.ui.address)
        .await?)
}

async fn invite_form(context: &Context) -> Result<Response, ApiError> {
    let token = context.param(0);
    let key = format!("invite:{}", environment_address(context));
    if !reserve_invite(context, &key).await? {
        return Ok(dead_link());
    }
    let Some(invitation) = open_invitation(context, token).await? else {
        return Ok(dead_link());
    };
    context.state.store.release_login_attempt(&key).await?;
    invite_page(
        context,
        StatusCode::OK,
        token,
        &invitation.username,
        &new_secret()?,
        "",
    )
}

async fn invite_submit(context: &Context) -> Result<Response, ApiError> {
    let form = &context.form;
    let token = context.param(0);
    check_pre_csrf(context, form.text("pre_csrf"))?;
    let key = format!("invite:{}", environment_address(context));
    if !reserve_invite(context, &key).await? {
        return Ok(dead_link());
    }
    let Some(invitation) = open_invitation(context, token).await? else {
        return Ok(dead_link());
    };

    let secret = form.text("totp_secret");
    let expected = invitation_signature(context, token, secret)?;
    if !constant_time_eq(&expected, form.text("totp_signature")) {
        return invite_page(
            context,
            StatusCode::BAD_REQUEST,
            token,
            &invitation.username,
            &new_secret()?,
            "Die Eingaben waren ungültig. Bitte richten Sie die Authenticator-App neu ein.",
        );
    }
    let retry = |sentence: &str| {
        invite_page(
            context,
            StatusCode::BAD_REQUEST,
            token,
            &invitation.username,
            secret,
            sentence,
        )
    };
    let chosen = form.text("password");
    if chosen != form.text("password_confirm") {
        return retry("Die Passwörter stimmen nicht überein.");
    }
    if chosen.chars().count() < password::MIN_PASSWORD_LENGTH {
        return retry(&format!(
            "Das Passwort muss mindestens {} Zeichen lang sein.",
            password::MIN_PASSWORD_LENGTH
        ));
    }

    let now = context.now();
    let step = totp::verify(
        secret,
        form.text("totp_code"),
        now.0.div_euclid(1_000_000),
        None,
    );
    let store = &context.state.store;
    let created = match step {
        Some(step) => {
            let typed = chosen.to_owned();
            let hash = blocking(move || password::hash(&typed))
                .await?
                .ok_or_else(|| ApiError::internal("password hashing failed"))?;
            let env = &context.state.env;
            store
                .redeem_invitation(&invitation, &hash, step, now, |id| {
                    seal::seal(env, id.to_string().as_bytes(), secret).ok()
                })
                .await?
        }
        None => None,
    };
    if created.is_none() {
        if open_invitation(context, token).await?.is_none()
            || store.ui_user_by_name(&invitation.username).await?.is_some()
        {
            return Ok(dead_link());
        }
        return retry("Der Bestätigungscode ist nicht korrekt. Bitte erneut versuchen.");
    }
    store.release_login_attempt(&key).await?;
    let mut response = see_other("/ui/login?invited=1");
    delete_cookie(&mut response, PRE_CSRF_COOKIE, INVITE_PATH);
    Ok(response)
}
