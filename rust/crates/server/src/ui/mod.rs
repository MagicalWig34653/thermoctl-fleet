//! The `/ui` actions of slice C: login, the own account and the user
//! administration. One table says who may reach each action and one function
//! enforces it; what is not in the table does not exist.
//!
//! Pages are placeholders (the status, the sentence and the few values a
//! form needs) until the templates are ported.

mod account;
mod login;
mod users;

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{HeaderMap, HeaderValue, Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, percent_decode_str, utf8_percent_encode};
use tokio::sync::Semaphore;

use crate::api::{self, ApiError, AppState, json_response, peer, read_limited};
use crate::auth::permission::{Access, Permission, Permissions};
use crate::auth::webauthn::{RelyingParty, origin_of};
use crate::crypto::{self, constant_time_eq};
use crate::settings::read_settings;
use crate::store::{Session, User};
use crate::time::Micros;

pub const SESSION_COOKIE: &str = "fleet_ui_session";
pub const PRE_CSRF_COOKIE: &str = "fleet_ui_pre_csrf";
/// Where the login leads back to: apartment pages only, so it can never leave
/// this service.
const RETURN_TO_COOKIE: &str = "fleet_ui_return_to";
const RETURN_TO_PATH: &str = "/ui/login";
const RETURN_TO_PREFIX: &str = "/ui/apartments/";
const RETURN_TO_MAX_AGE: u64 = 600;
/// `urllib.parse.quote` with its default `safe="/"`.
const QUOTED: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'_')
    .remove(b'.')
    .remove(b'-')
    .remove(b'~')
    .remove(b'/');
/// Forms of these pages are small; a passkey is a few kilobytes.
const MAX_FORM: usize = 1024 * 1024;
const NOT_FOUND: &str = "Seite nicht gefunden";
const STALE: &str = "Das passt nicht zum aktuellen Stand. Laden Sie die Seite neu.";
const MAX_ID: i64 = i32::MAX as i64;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Handler {
    /// Behind its guard, not ported yet.
    Later,
    LoginForm,
    LoginSubmit,
    LoginPasskeyBegin,
    LoginWebauthnBegin,
    LoginPasskeySubmit,
    InviteForm,
    InviteSubmit,
    Logout,
    PasskeyRegisterBegin,
    PasskeyRegisterComplete,
    PasskeyDelete,
    Profile,
    Reauth,
    ReauthPasskey,
    Password,
    TotpStart,
    TotpConfirm,
    TotpCancel,
    RevokeDevices,
    RoleNew,
    RoleEditForm,
    RoleEdit,
    RoleDelete,
    Invite,
    InvitationRevoke,
    UserRole,
    UserLock,
    UserUnlock,
    UserDelete,
}

pub struct Route {
    pub method: Method,
    pub path: &'static str,
    pub access: Access,
    handler: Handler,
}

macro_rules! routes {
    ($($method:ident $path:literal $access:ident $(($permission:ident))? => $handler:ident,)+) => {
        &[$(Route {
            method: Method::$method,
            path: $path,
            access: Access::$access $((Permission::$permission))?,
            handler: Handler::$handler,
        },)+]
    };
}

/// Every action, in the order of the Python routes: the first path that
/// matches wins.
pub const ROUTES: &[Route] = routes![
    GET "/ui/login" Anyone => LoginForm,
    POST "/ui/login/webauthn/begin" Anyone => LoginWebauthnBegin,
    POST "/ui/login/passkey/begin" Anyone => LoginPasskeyBegin,
    POST "/ui/login/passkey" Anyone => LoginPasskeySubmit,
    POST "/ui/login" Anyone => LoginSubmit,
    GET "/ui/invite/{token}" Anyone => InviteForm,
    POST "/ui/invite/{token}" Anyone => InviteSubmit,
    POST "/ui/logout" Account => Logout,
    POST "/ui/account/webauthn/register/begin" Account => PasskeyRegisterBegin,
    POST "/ui/account/webauthn/register/complete" Account => PasskeyRegisterComplete,
    POST "/ui/account/webauthn/delete" Account => PasskeyDelete,
    GET "/ui/" Needs(View) => Later,
    GET "/ui/tasks" Needs(View) => Later,
    GET "/ui/funk" Needs(View) => Later,
    GET "/ui/apartments" Needs(View) => Later,
    GET "/ui/inventory" Needs(InventoryManage) => Later,
    POST "/ui/inventory/properties" Needs(InventoryManage) => Later,
    POST "/ui/inventory/apartments" Needs(InventoryManage) => Later,
    POST "/ui/inventory/devices" Needs(InventoryManage) => Later,
    GET "/ui/inventory/apartments/{apartment_id}/edit" Needs(InventoryManage) => Later,
    POST "/ui/inventory/apartments/{apartment_id}/edit" Needs(InventoryManage) => Later,
    GET "/ui/inventory/properties/{property_id}/edit" Needs(InventoryManage) => Later,
    POST "/ui/inventory/properties/{property_id}/edit" Needs(InventoryManage) => Later,
    GET "/ui/inventory/properties/{property_id}/remove" Needs(InventoryManage) => Later,
    POST "/ui/inventory/properties/{property_id}/remove" Needs(InventoryManage) => Later,
    GET "/ui/inventory/apartments/{apartment_id}/remove" Needs(InventoryManage) => Later,
    POST "/ui/inventory/apartments/{apartment_id}/remove" Needs(InventoryManage) => Later,
    GET "/ui/inventory/devices/{device_id}/prepare" Needs(InventoryManage) => Later,
    POST "/ui/inventory/devices/{device_id}/prepare" Needs(InventoryManage) => Later,
    GET "/ui/inventory/devices/confirm" Needs(InventoryManage) => Later,
    POST "/ui/inventory/devices/{device_id}/confirm" Needs(InventoryManage) => Later,
    GET "/ui/inventory/apartments/{apartment_id}/replace-device" Needs(InventoryManage) => Later,
    POST "/ui/inventory/apartments/{apartment_id}/replace-device" Needs(InventoryManage) => Later,
    POST "/ui/inventory/devices/{device_id}/state" Needs(InventoryManage) => Later,
    GET "/ui/apartments/{apartment_id}/commands/{command}/confirm" Needs(CommandsSend) => Later,
    POST "/ui/apartments/{apartment_id}/commands/{command}/confirm" Needs(CommandsSend) => Later,
    GET "/ui/apartments/{apartment_id}/desired-state/edit" Needs(DesiredStateEdit) => Later,
    POST "/ui/apartments/{apartment_id}/desired-state/edit" Needs(DesiredStateEdit) => Later,
    POST "/ui/apartments/{apartment_id}/desired-state/confirm" Needs(DesiredStateEdit) => Later,
    GET "/ui/rollouts" Needs(View) => Later,
    GET "/ui/rollouts/new" Needs(RolloutsManage) => Later,
    POST "/ui/rollouts/new" Needs(RolloutsManage) => Later,
    POST "/ui/rollouts/confirm" Needs(RolloutsManage) => Later,
    GET "/ui/rollouts/{rollout_id}" Needs(View) => Later,
    POST "/ui/rollouts/{rollout_id}/resume" Needs(RolloutsManage) => Later,
    POST "/ui/rollouts/{rollout_id}/cancel" Needs(RolloutsManage) => Later,
    POST "/ui/apartments/{apartment_id:path}/restore" Needs(BackupsManage) => Later,
    GET "/ui/apartments/{apartment_id:path}/backups/{backup_id}/download" Needs(BackupsManage) => Later,
    GET "/ui/apartments/{apartment_id:path}/commands/{command_id}/bundle/download" Needs(CommandsSend) => Later,
    GET "/ui/apartments/{apartment_id}/tenant-change/confirm" Needs(TenantChange) => Later,
    POST "/ui/apartments/{apartment_id}/tenant-change/confirm" Needs(TenantChange) => Later,
    POST "/ui/apartments/{apartment_id:path}/faults/acknowledge" Needs(FaultsAcknowledge) => Later,
    GET "/ui/apartments/{apartment_id:path}" Needs(View) => Later,
    GET "/ui/account/webauthn" Account => Later,
    GET "/ui/account" Account => Later,
    POST "/ui/account/profile" Account => Profile,
    POST "/ui/account/reauth" Account => Reauth,
    POST "/ui/account/reauth/passkey" Account => ReauthPasskey,
    POST "/ui/account/password" Account => Password,
    POST "/ui/account/totp/start" Account => TotpStart,
    GET "/ui/account/totp/qr" Account => Later,
    POST "/ui/account/totp/confirm" Account => TotpConfirm,
    POST "/ui/account/totp/cancel" Account => TotpCancel,
    POST "/ui/account/devices/revoke" Account => RevokeDevices,
    GET "/ui/users" Needs(UsersManage) => Later,
    GET "/ui/users/roles/new" Needs(UsersManage) => Later,
    POST "/ui/users/roles/new" Needs(UsersManage) => RoleNew,
    GET "/ui/users/roles/{role_id}/edit" Needs(UsersManage) => RoleEditForm,
    POST "/ui/users/roles/{role_id}/edit" Needs(UsersManage) => RoleEdit,
    POST "/ui/users/roles/{role_id}/delete" Needs(UsersManage) => RoleDelete,
    POST "/ui/users/invite" Needs(UsersManage) => Invite,
    POST "/ui/users/invitations/{invitation_id}/revoke" Needs(UsersManage) => InvitationRevoke,
    POST "/ui/users/{user_id}/role" Needs(UsersManage) => UserRole,
    POST "/ui/users/{user_id}/lock" Needs(UsersManage) => UserLock,
    POST "/ui/users/{user_id}/unlock" Needs(UsersManage) => UserUnlock,
    POST "/ui/users/{user_id}/delete" Needs(UsersManage) => UserDelete,
    GET "/ui/external" Needs(View) => Later,
    POST "/ui/external" Needs(InventoryManage) => Later,
    POST "/ui/external/{instance_id}/revoke" Needs(InventoryManage) => Later,
    GET "/ui/external/{instance_id}/backups" Needs(View) => Later,
    POST "/ui/external/{instance_id}/backups/request" Needs(BackupsManage) => Later,
    GET "/ui/external/{instance_id}/backups/{backup_id}/download" Needs(BackupsManage) => Later,
    GET "/ui/settings" Needs(SettingsManage) => Later,
    POST "/ui/settings" Needs(SettingsManage) => Later,
    POST "/ui/settings/test-notification" Needs(SettingsManage) => Later,
];

/// The parameters of `path` under `pattern`. `{name}` is one segment,
/// `{name:path}` any number of them, as in Starlette.
fn matches<'p>(pattern: &str, path: &'p str) -> Option<Vec<&'p str>> {
    let Some(open) = pattern.find('{') else {
        return (pattern == path).then(Vec::new);
    };
    let close = open + pattern[open..].find('}')?;
    let rest = path.strip_prefix(&pattern[..open])?;
    let greedy = pattern[open..close].ends_with(":path");
    let after = &pattern[close + 1..];
    let longest = if greedy {
        rest.len()
    } else {
        rest.find('/').unwrap_or(rest.len())
    };
    let shortest = usize::from(!greedy);
    (shortest..=longest)
        .rev()
        .filter(|&end| rest.is_char_boundary(end))
        .find_map(|end| {
            let mut found = matches(after, &rest[end..])?;
            found.insert(0, &rest[..end]);
            Some(found)
        })
}

// --- The request -----------------------------------------------------------------

/// The fields of a form. Never printed: they hold passwords and codes.
#[derive(Default)]
struct Form(Vec<(String, String)>);

impl Form {
    fn parse(headers: &HeaderMap, body: &[u8]) -> Self {
        let urlencoded = headers
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.split(';').next())
            .is_some_and(|v| {
                v.trim()
                    .eq_ignore_ascii_case("application/x-www-form-urlencoded")
            });
        if !urlencoded {
            return Self::default();
        }
        Self(
            form_urlencoded::parse(body)
                .map(|(k, v)| (k.into_owned(), v.into_owned()))
                .collect(),
        )
    }

    /// The last value of a repeated field counts.
    fn get(&self, name: &str) -> Option<&str> {
        self.0
            .iter()
            .rev()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }

    fn all(&self, name: &str) -> impl Iterator<Item = &str> {
        self.0
            .iter()
            .filter(move |(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }

    /// An empty field is a missing one, as FastAPI reads forms.
    fn optional(&self, name: &str) -> Option<&str> {
        self.get(name).filter(|v| !v.is_empty())
    }

    fn text(&self, name: &str) -> &str {
        self.optional(name).unwrap_or_default()
    }

    fn required(&self, name: &str) -> Result<&str, ApiError> {
        self.optional(name).ok_or_else(invalid)
    }

    fn limited(&self, name: &str, max_chars: usize) -> Result<&str, ApiError> {
        let value = self.text(name);
        (value.chars().count() <= max_chars)
            .then_some(value)
            .ok_or_else(invalid)
    }

    fn number(&self, name: &str) -> Result<Option<i64>, ApiError> {
        self.optional(name).map(id).transpose()
    }
}

/// A database number in the range Python accepts.
fn id(text: &str) -> Result<i64, ApiError> {
    text.trim()
        .parse::<i64>()
        .ok()
        .filter(|n| (1..=MAX_ID).contains(n))
        .ok_or_else(invalid)
}

fn invalid() -> ApiError {
    ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, "Invalid request.")
}

/// Starlette's reading of the `Cookie` header: the last pair of a name wins.
fn cookie<'h>(headers: &'h HeaderMap, name: &str) -> Option<&'h str> {
    let line = headers.get(header::COOKIE)?.to_str().ok()?;
    line.split(';')
        .filter_map(|pair| pair.split_once('='))
        .filter(|(key, _)| key.trim() == name)
        .map(|(_, value)| {
            let value = value.trim();
            value
                .strip_prefix('"')
                .and_then(|v| v.strip_suffix('"'))
                .unwrap_or(value)
        })
        .next_back()
}

fn check_csrf(expected: Option<&str>, presented: Option<&str>) -> Result<(), ApiError> {
    match (expected.filter(|e| !e.is_empty()), presented) {
        (Some(expected), Some(presented)) if constant_time_eq(expected, presented) => Ok(()),
        _ => Err(ApiError::new(
            StatusCode::FORBIDDEN,
            "Invalid or missing CSRF token.",
        )),
    }
}

/// A logged-in account. Never printed: it carries the session's secrets.
struct Visitor {
    user: User,
    session: Session,
    token_hash: String,
    permissions: Permissions,
}

struct Context {
    state: AppState,
    headers: HeaderMap,
    peer: Option<std::net::IpAddr>,
    form: Form,
    params: Vec<String>,
}

impl Context {
    fn param(&self, index: usize) -> &str {
        self.params.get(index).map_or("", String::as_str)
    }

    fn now(&self) -> Micros {
        Micros::now()
    }

    /// The passkey domain of this installation, `None` if not configured.
    async fn relying_party(&self) -> Result<Option<RelyingParty>, ApiError> {
        const PUBLIC_URL: &str = "FLEET_PUBLIC_URL";
        const NAME: &str = "FLEET_WEBAUTHN_RP_NAME";
        let env = &self.state.env;
        let values = read_settings(
            &self.state.store,
            env,
            &[(PUBLIC_URL, "", false), (NAME, "thermoctl-fleet", false)],
        )
        .await
        .map_err(ApiError::internal)?;
        let public = values.get(PUBLIC_URL).map_or("", String::as_str);
        let (address, host) = origin_of(public);
        // These two are never read from the database.
        let origin = env
            .non_empty("FLEET_WEBAUTHN_ORIGIN")
            .map_or(address, str::to_owned);
        let id = env
            .non_empty("FLEET_WEBAUTHN_RP_ID")
            .map_or(host, str::to_owned);
        let name = values.get(NAME).cloned().unwrap_or_default();
        Ok((!origin.is_empty() && !id.is_empty()).then_some(RelyingParty { origin, id, name }))
    }
}

async fn visitor(state: &AppState, headers: &HeaderMap) -> Result<Option<Visitor>, ApiError> {
    let Some(token) = cookie(headers, SESSION_COOKIE).filter(|t| !t.is_empty()) else {
        return Ok(None);
    };
    let store = &state.store;
    let token_hash = crypto::hash_token(token);
    let Some(session) = store.ui_session(&token_hash).await? else {
        return Ok(None);
    };
    let now = Micros::now();
    if now > session.expires_at || now > session.last_seen_at.plus(state.config.ui.session_idle) {
        return Ok(None);
    }
    let Some(user) = store.ui_user(session.user_id).await? else {
        return Ok(None);
    };
    if user
        .locked_until
        .is_some_and(|until| until >= crate::store::manual_lock_until())
    {
        return Ok(None);
    }
    store.touch_ui_session(session.id, now).await?;
    let permissions = store.role_permissions(user.role_id).await?;
    Ok(Some(Visitor {
        user,
        session,
        token_hash,
        permissions,
    }))
}

/// Locked by hand, or for a while after failed attempts.
fn is_locked(user: &User, now: Micros) -> bool {
    user.locked_until.is_some_and(|until| now < until)
}

/// The one permission check. `Ok(None)` only for actions open to anyone.
async fn guard(
    access: Access,
    context: &Context,
    method: &Method,
    path: &str,
) -> Result<Option<Visitor>, Response> {
    if access == Access::Anyone {
        return Ok(None);
    }
    let found = visitor(&context.state, &context.headers)
        .await
        .map_err(IntoResponse::into_response)?;
    let Some(visitor) = found else {
        return Err(not_logged_in(method, path));
    };
    if *method != Method::GET {
        check_csrf(
            Some(&visitor.session.csrf_token),
            context.form.get("csrf_token"),
        )
        .map_err(IntoResponse::into_response)?;
    }
    match access {
        Access::Needs(permission) if !visitor.permissions.has(permission) => Err(refusal(
            &context.headers,
            StatusCode::FORBIDDEN,
            "Missing permission.",
            "Keine Berechtigung",
        )),
        _ => Ok(Some(visitor)),
    }
}

/// Sends to the login. A link from an alarm mail is remembered: a click in a
/// webmail arrives without the `SameSite=Strict` session cookie even when
/// logged in.
fn not_logged_in(method: &Method, path: &str) -> Response {
    let mut response = ApiError::new(StatusCode::SEE_OTHER, "Not logged in.").into_response();
    response
        .headers_mut()
        .insert(header::LOCATION, HeaderValue::from_static("/ui/login"));
    // As Starlette reads the path of a request's URL.
    let path = path
        .replace('?', "%3F")
        .replace('#', "%23")
        .replace('\\', "%5C")
        .replace(['\t', '\r', '\n'], "");
    if *method == Method::GET && path.starts_with(RETURN_TO_PREFIX) {
        // Quoted, as Python writes a value with a slash.
        set_cookie(
            &mut response,
            RETURN_TO_COOKIE,
            &format!("\"{}\"", utf8_percent_encode(&path, QUOTED)),
            RETURN_TO_MAX_AGE,
            RETURN_TO_PATH,
        );
    }
    response
}

fn wants_page(headers: &HeaderMap) -> bool {
    headers
        .get(header::ACCEPT)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.contains("text/html"))
}

/// A browser gets a page, everything else the JSON error.
fn refusal(headers: &HeaderMap, status: StatusCode, detail: &str, sentence: &str) -> Response {
    if wants_page(headers) {
        page(status, sentence)
    } else {
        ApiError::new(status, detail).into_response()
    }
}

// --- Answers ---------------------------------------------------------------------

fn escape(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&#34;")
        .replace('\'', "&#39;")
}

fn html(status: StatusCode, body: String) -> Response {
    let mut response = Response::new(Body::from(body));
    *response.status_mut() = status;
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/html; charset=utf-8"),
    );
    response
}

/// The placeholder for a template: one sentence.
fn page(status: StatusCode, sentence: &str) -> Response {
    html(
        status,
        format!("<!doctype html>\n<p>{}</p>\n", escape(sentence)),
    )
}

fn see_other(location: &str) -> Response {
    let mut response = api::empty(StatusCode::SEE_OTHER);
    if let Ok(value) = HeaderValue::from_str(location) {
        response.headers_mut().insert(header::LOCATION, value);
    }
    response
}

fn add_cookie(response: &mut Response, line: &str) {
    if let Ok(value) = HeaderValue::from_str(line) {
        response.headers_mut().append(header::SET_COOKIE, value);
    }
}

fn set_cookie(response: &mut Response, name: &str, value: &str, max_age: u64, path: &str) {
    add_cookie(
        response,
        &format!(
            "{name}={value}; HttpOnly; Max-Age={max_age}; Path={path}; SameSite=strict; Secure"
        ),
    );
}

fn delete_cookie(response: &mut Response, name: &str, path: &str) {
    let now = jiff::Timestamp::now().strftime("%a, %d %b %Y %H:%M:%S GMT");
    add_cookie(
        response,
        &format!("{name}=\"\"; expires={now}; Max-Age=0; Path={path}; SameSite=lax"),
    );
}

fn random_token() -> Result<String, ApiError> {
    crypto::token_urlsafe::<32>().map_err(ApiError::internal)
}

// --- Dispatch --------------------------------------------------------------------

pub async fn handle(State(state): State<AppState>, request: Request) -> Response {
    let peer = peer(&request);
    let (parts, body) = request.into_parts();
    let path = percent_decode_str(parts.uri.path())
        .decode_utf8_lossy()
        .into_owned();
    let mut other_method = false;
    let found = ROUTES.iter().find_map(|route| {
        let params = matches(route.path, &path)?;
        if route.method != parts.method {
            other_method = true;
            return None;
        }
        Some((route, params.into_iter().map(str::to_owned).collect()))
    });
    let Some((route, params)) = found else {
        return if other_method {
            ApiError::new(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed").into_response()
        } else {
            refusal(
                &parts.headers,
                StatusCode::NOT_FOUND,
                "Not Found",
                NOT_FOUND,
            )
        };
    };
    let form = if parts.method == Method::GET {
        Form::default()
    } else {
        match read_limited(body, MAX_FORM).await {
            Ok(bytes) => Form::parse(&parts.headers, &bytes),
            Err(error) => return error.into_response(),
        }
    };
    let context = Context {
        state,
        headers: parts.headers,
        peer,
        form,
        params,
    };
    let visitor = match guard(route.access, &context, &parts.method, &path).await {
        Ok(visitor) => visitor,
        Err(response) => return response,
    };
    let answer = match visitor {
        None => login::handle(route.handler, &context).await,
        Some(visitor) => match route.handler {
            Handler::Later => Ok(api::empty(StatusCode::NOT_IMPLEMENTED)),
            Handler::RoleNew
            | Handler::RoleEditForm
            | Handler::RoleEdit
            | Handler::RoleDelete
            | Handler::Invite
            | Handler::InvitationRevoke
            | Handler::UserRole
            | Handler::UserLock
            | Handler::UserUnlock
            | Handler::UserDelete => users::handle(route.handler, &context, &visitor).await,
            _ => account::handle(route.handler, &context, &visitor).await,
        },
    };
    // A person reads a sentence: a form sent past the browser's own checks, or
    // something that is gone meanwhile.
    answer.unwrap_or_else(|error| {
        let sentence = match error.status() {
            StatusCode::BAD_REQUEST => STALE,
            StatusCode::NOT_FOUND => NOT_FOUND,
            _ => return error.into_response(),
        };
        if wants_page(&context.headers) {
            page(error.status(), sentence)
        } else {
            error.into_response()
        }
    })
}

/// The passkey options, the only JSON these pages answer with.
fn json(value: &serde_json::Value) -> Response {
    json_response(StatusCode::OK, value)
}

/// Each password check holds 64 MiB; more of them at once than this wait.
const PASSWORD_CHECKS: usize = 8;

/// Argon2 off the request threads, so that it does not stall other requests.
async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> T + Send + 'static,
) -> Result<T, ApiError> {
    static SLOTS: Semaphore = Semaphore::const_new(PASSWORD_CHECKS);
    let slot = SLOTS.acquire().await.map_err(ApiError::internal)?;
    tokio::task::spawn_blocking(move || {
        // Held by the work itself: it goes on when the caller hangs up.
        let _slot = slot;
        work()
    })
    .await
    .map_err(ApiError::internal)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_pattern_matches_as_in_starlette() {
        assert_eq!(matches("/ui/users", "/ui/users"), Some(vec![]));
        assert_eq!(matches("/ui/users", "/ui/users/"), None);
        assert_eq!(
            matches("/ui/users/{id}/lock", "/ui/users/7/lock"),
            Some(vec!["7"])
        );
        assert_eq!(matches("/ui/users/{id}/lock", "/ui/users//lock"), None);
        assert_eq!(matches("/ui/users/{id}/lock", "/ui/users/7/8/lock"), None);
        assert_eq!(
            matches("/ui/a/{x:path}/restore", "/ui/a/b/c/restore"),
            Some(vec!["b/c"])
        );
        assert_eq!(matches("/ui/a/{x:path}", "/ui/a/"), Some(vec![""]));
    }

    #[test]
    fn the_last_cookie_of_a_name_counts() {
        let mut headers = HeaderMap::new();
        headers.insert(
            header::COOKIE,
            HeaderValue::from_static("a=1; fleet_ui_session=\"x\"; fleet_ui_session=y"),
        );
        assert_eq!(cookie(&headers, SESSION_COOKIE), Some("y"));
        assert_eq!(cookie(&headers, "a"), Some("1"));
        assert_eq!(cookie(&headers, "b"), None);
    }

    #[test]
    fn a_token_must_be_there_and_equal() {
        assert!(check_csrf(Some("abc"), Some("abc")).is_ok());
        for (expected, presented) in [
            (None, None),
            (None, Some("")),
            (Some(""), Some("")),
            (Some("abc"), None),
            (Some("abc"), Some("abd")),
            (Some("abc"), Some("ab")),
        ] {
            assert!(
                check_csrf(expected, presented).is_err(),
                "{expected:?} {presented:?}"
            );
        }
    }

    #[tokio::test]
    async fn only_a_few_passwords_are_checked_at_once() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        static RUNNING: AtomicUsize = AtomicUsize::new(0);
        static MOST: AtomicUsize = AtomicUsize::new(0);
        let work = || {
            MOST.fetch_max(RUNNING.fetch_add(1, Ordering::SeqCst) + 1, Ordering::SeqCst);
            std::thread::sleep(std::time::Duration::from_millis(20));
            RUNNING.fetch_sub(1, Ordering::SeqCst);
        };
        // Every other caller gives up at once, as a closed connection does.
        for number in 0..60 {
            let caller = tokio::spawn(blocking(work));
            tokio::task::yield_now().await;
            if number % 2 == 0 {
                caller.abort();
            }
        }
        blocking(|| ()).await.unwrap();
        while RUNNING.load(Ordering::SeqCst) > 0 {
            tokio::task::yield_now().await;
        }
        let most = MOST.load(Ordering::SeqCst);
        assert!((1..=PASSWORD_CHECKS).contains(&most), "{most} at once");
    }

    #[test]
    fn only_login_and_invitations_are_open_to_anyone() {
        for route in ROUTES {
            let open = route.path.starts_with("/ui/login") || route.path.starts_with("/ui/invite/");
            assert_eq!(route.access == Access::Anyone, open, "{}", route.path);
        }
    }
}
