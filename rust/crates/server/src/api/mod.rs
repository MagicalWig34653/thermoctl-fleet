//! The HTTP surface of the device API (`fleet/app.py`, `fleet/auth.py`,
//! `fleet/hardening.py`). Order of the checks follows FastAPI: a body that is
//! not JSON is refused first, then authentication, then the model.

mod commands;
mod device;
mod registration;
mod uploads;

use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;

use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::{ConnectInfo, Request, State};
use axum::http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, header};
use axum::middleware::{self, Next};
use axum::response::Response;
use axum::routing::{any, get, post};
use futures_util::StreamExt;
use serde::Serialize;
use serde::de::DeserializeOwned;
use tokio::sync::watch;

use crate::blobs::BlobRoot;
use crate::config::{ServerConfig, in_networks};
use crate::crypto::{self, constant_time_eq};
use crate::settings::Env;
use crate::store::Store;

/// Cap for JSON bodies without a tighter one of their own.
const MAX_JSON_BODY: usize = 16 * 1024 * 1024;

#[derive(Clone)]
pub struct AppState(Arc<Inner>);

pub struct Inner {
    pub store: Store,
    pub config: ServerConfig,
    pub env: Env,
    pub backups: BlobRoot,
    pub bundles: BlobRoot,
    /// Compared with the password typed for a name nobody has.
    pub unknown_name_hash: String,
    /// Turns `true` when the server stops, so that open streams end.
    pub shutdown: watch::Receiver<bool>,
}

impl std::ops::Deref for AppState {
    type Target = Inner;

    fn deref(&self) -> &Inner {
        &self.0
    }
}

impl AppState {
    pub fn new(inner: Inner) -> Self {
        Self(Arc::new(inner))
    }
}

/// An HTTP refusal, `{"detail": ...}` as FastAPI writes it.
#[derive(Debug)]
pub struct ApiError {
    status: StatusCode,
    body: Option<serde_json::Value>,
    headers: Vec<(HeaderName, &'static str)>,
}

impl ApiError {
    pub fn new(status: StatusCode, detail: impl Into<String>) -> Self {
        Self {
            status,
            body: Some(serde_json::json!({ "detail": detail.into() })),
            headers: Vec::new(),
        }
    }

    pub fn header(mut self, name: HeaderName, value: &'static str) -> Self {
        self.headers.push((name, value));
        self
    }

    /// A 422. The wording differs from pydantic's; the input is never echoed.
    pub fn invalid(location: &str, message: impl Into<String>) -> Self {
        let message: String = message.into();
        Self {
            status: StatusCode::UNPROCESSABLE_ENTITY,
            body: Some(serde_json::json!({
                "detail": [{"loc": [location], "msg": message, "type": "value_error"}]
            })),
            headers: Vec::new(),
        }
    }

    /// Logs the cause, tells the caller nothing.
    pub fn internal(cause: impl std::fmt::Display) -> Self {
        tracing::error!(%cause, "Request failed");
        Self {
            status: StatusCode::INTERNAL_SERVER_ERROR,
            body: None,
            headers: Vec::new(),
        }
    }

    pub(crate) fn status(&self) -> StatusCode {
        self.status
    }

    pub fn into_response(self) -> Response {
        let mut response = match &self.body {
            Some(body) => json_response(self.status, body),
            None => {
                let mut response = Response::new(Body::from("Internal Server Error"));
                *response.status_mut() = self.status;
                response.headers_mut().insert(
                    header::CONTENT_TYPE,
                    HeaderValue::from_static("text/plain; charset=utf-8"),
                );
                response
            }
        };
        for (name, value) in self.headers {
            response
                .headers_mut()
                .insert(name, HeaderValue::from_static(value));
        }
        response
    }
}

impl axum::response::IntoResponse for ApiError {
    fn into_response(self) -> Response {
        ApiError::into_response(self)
    }
}

impl From<crate::db::DbError> for ApiError {
    fn from(error: crate::db::DbError) -> Self {
        Self::internal(error)
    }
}

impl From<std::io::Error> for ApiError {
    fn from(error: std::io::Error) -> Self {
        Self::internal(error.kind())
    }
}

pub type ApiResult = Result<Response, ApiError>;

pub fn empty(status: StatusCode) -> Response {
    let mut response = Response::new(Body::empty());
    *response.status_mut() = status;
    response
}

/// The 204 of a FastAPI route that returns nothing still names a JSON type.
pub fn no_content() -> Response {
    let mut response = empty(StatusCode::NO_CONTENT);
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    response
}

pub fn json_response(status: StatusCode, value: &impl Serialize) -> Response {
    match serde_json::to_vec(value) {
        Ok(bytes) => {
            let mut response = Response::new(Body::from(bytes));
            *response.status_mut() = status;
            response.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/json"),
            );
            response
        }
        Err(error) => ApiError::internal(error).into_response(),
    }
}

pub fn too_large(limit: usize) -> ApiError {
    ApiError::new(
        StatusCode::PAYLOAD_TOO_LARGE,
        format!("Request body exceeds {limit} bytes."),
    )
}

/// The `Content-Length` header, if it is a number.
pub fn declared_length(headers: &HeaderMap) -> Option<u64> {
    headers
        .get(header::CONTENT_LENGTH)?
        .to_str()
        .ok()?
        .trim()
        .parse()
        .ok()
}

pub async fn read_limited(body: Body, limit: usize) -> Result<Vec<u8>, ApiError> {
    let mut stream = body.into_data_stream();
    let mut out = Vec::new();
    while let Some(chunk) = stream.next().await {
        let chunk: Bytes =
            chunk.map_err(|_| ApiError::new(StatusCode::BAD_REQUEST, "Request body failed."))?;
        if chunk.len() > limit.saturating_sub(out.len()) {
            return Err(too_large(limit));
        }
        out.extend_from_slice(&chunk);
    }
    Ok(out)
}

fn is_json(headers: &HeaderMap) -> bool {
    let Some(value) = headers
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
    else {
        return false;
    };
    let media = value.split(';').next().unwrap_or_default().trim();
    let Some((main, sub)) = media.split_once('/') else {
        return false;
    };
    main.eq_ignore_ascii_case("application")
        && (sub.eq_ignore_ascii_case("json") || sub.to_ascii_lowercase().ends_with("+json"))
}

/// A request body decoded as far as FastAPI does before authentication.
pub struct JsonBody(Option<serde_json::Value>);

impl JsonBody {
    pub async fn read(headers: &HeaderMap, body: Body) -> Result<Self, ApiError> {
        let bytes = read_limited(body, MAX_JSON_BODY).await?;
        if bytes.is_empty() || !is_json(headers) {
            return Ok(Self(None));
        }
        serde_json::from_slice(&bytes)
            .map(|value| Self(Some(value)))
            .map_err(|_| ApiError::invalid("body", "JSON decode error"))
    }

    pub fn model<T: DeserializeOwned>(self) -> Result<T, ApiError> {
        let value = self
            .0
            .ok_or_else(|| ApiError::invalid("body", "Field required"))?;
        serde_json::from_value(value).map_err(|error| ApiError::invalid("body", error.to_string()))
    }
}

/// The token of `Authorization: Bearer <token>`.
pub fn bearer(headers: &HeaderMap) -> Result<String, ApiError> {
    let unauthenticated = || {
        ApiError::new(
            StatusCode::UNAUTHORIZED,
            "Missing or malformed bearer token.",
        )
        .header(header::WWW_AUTHENTICATE, "Bearer")
    };
    let value = headers
        .get(header::AUTHORIZATION)
        .ok_or_else(unauthenticated)?;
    // Latin-1, as the Python server reads header values.
    let text: String = value.as_bytes().iter().map(|&b| char::from(b)).collect();
    match text.split_once(' ') {
        Some((scheme, token))
            if scheme.eq_ignore_ascii_case("bearer") && !token.trim().is_empty() =>
        {
            Ok(token.to_owned())
        }
        _ => Err(unauthenticated()),
    }
}

fn forbidden() -> ApiError {
    ApiError::new(StatusCode::FORBIDDEN, "Not authorized for this apartment.")
}

fn reauth_required() -> ApiError {
    ApiError::new(
        StatusCode::UNAUTHORIZED,
        "Token rotated; re-authenticate via the token-rotation challenge.",
    )
    .header(header::WWW_AUTHENTICATE, "Bearer error=\"reauth_required\"")
}

/// For routes without an apartment in the address: the token names it.
pub async fn apartment_by_token(store: &Store, headers: &HeaderMap) -> Result<String, ApiError> {
    let hash = crypto::hash_token(&bearer(headers)?);
    if let Some(apartment) = store.apartment_by_token_hash(&hash).await? {
        return Ok(apartment);
    }
    if store.apartment_by_old_token_hash(&hash).await?.is_some() {
        return Err(reauth_required());
    }
    Err(forbidden())
}

/// For `/v1/events/{apartment}`: the token is checked against that apartment.
pub async fn apartment_by_address(
    store: &Store,
    headers: &HeaderMap,
    apartment: &str,
) -> Result<(), ApiError> {
    let hash = crypto::hash_token(&bearer(headers)?);
    if let Some(stored) = store.apartment_token_hash(apartment).await?
        && constant_time_eq(&hash, &stored)
    {
        return Ok(());
    }
    if store.apartment_by_old_token_hash(&hash).await?.as_deref() == Some(apartment) {
        return Err(reauth_required());
    }
    Err(forbidden())
}

/// The token-rotation routes want the token that was just revoked.
pub async fn require_old_token(
    store: &Store,
    headers: &HeaderMap,
    apartment: &str,
) -> Result<(), ApiError> {
    let hash = crypto::hash_token(&bearer(headers)?);
    match store.apartment_old_token_hash(apartment).await? {
        Some(stored) if constant_time_eq(&hash, &stored) => Ok(()),
        _ => Err(forbidden()),
    }
}

/// The address requests are throttled by. `X-Forwarded-For` counts only when
/// the peer itself is a trusted proxy.
pub fn client_ip(trusted: &[(IpAddr, u8)], headers: &HeaderMap, peer: Option<IpAddr>) -> String {
    let Some(peer) = peer else {
        return "unknown".to_owned();
    };
    let direct = peer.to_string();
    if !in_networks(trusted, peer) {
        return direct;
    }
    // Every header line counts: a proxy may add its own instead of extending
    // the one it was given. Read as Latin-1, as the Python server does.
    let lines: Vec<String> = headers
        .get_all("x-forwarded-for")
        .iter()
        .map(|line| line.as_bytes().iter().map(|&b| char::from(b)).collect())
        .collect();
    let chain = lines
        .iter()
        .flat_map(|line| line.split(','))
        .filter(|entry| !entry.trim().is_empty());
    for entry in chain.rev() {
        let candidate = strip_port(entry);
        match candidate.parse::<IpAddr>() {
            Ok(address) if in_networks(trusted, address) => {}
            // As Python: the text of the entry, not a normalised form.
            Ok(_) => return candidate.to_owned(),
            Err(_) => return direct,
        }
    }
    direct
}

fn strip_port(entry: &str) -> &str {
    let entry = entry.trim();
    if let Some(rest) = entry.strip_prefix('[') {
        return rest.split_once(']').map_or(entry, |(address, _)| address);
    }
    match entry.split_once(':') {
        Some((host, port)) if !port.contains(':') && entry.contains('.') => host,
        _ => entry,
    }
}

pub fn peer(request: &Request) -> Option<IpAddr> {
    request
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|info| info.0.ip())
}

async fn security_headers(request: Request, next: Next) -> Response {
    let strict = request.uri().path() == "/healthz" || request.uri().path().starts_with("/v1/");
    let ui = request.uri().path().starts_with("/ui");
    let mut response = next.run(request).await;
    let headers = response.headers_mut();
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    if ui {
        headers.insert(
            header::CONTENT_SECURITY_POLICY,
            HeaderValue::from_static("default-src 'self'; script-src 'self'"),
        );
        headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    }
    if strict {
        headers.insert(
            header::CONTENT_SECURITY_POLICY,
            HeaderValue::from_static("default-src 'none'"),
        );
    }
    if strict || ui {
        headers.insert(header::X_FRAME_OPTIONS, HeaderValue::from_static("DENY"));
        headers.insert(
            header::REFERRER_POLICY,
            HeaderValue::from_static("no-referrer"),
        );
    }
    response
}

/// Every JSON body under `/v1/` without a cap of its own.
const MAX_JSON_BODY_BYTES: usize = 1024 * 1024;

/// These routes stream their body and enforce their own cap.
fn is_upload(path: &str) -> bool {
    path == "/v1/backups"
        || path == "/v1/external/backups"
        || path
            .strip_prefix("/v1/commands/")
            .and_then(|rest| rest.strip_suffix("/bundle"))
            .is_some_and(|id| !id.is_empty() && !id.contains('/'))
}

/// The caps on JSON bodies, applied before anything else. Also refuses
/// `HEAD`, which the Python routes do not answer.
async fn body_limits(State(state): State<AppState>, request: Request, next: Next) -> Response {
    if request.method() == Method::HEAD {
        return method_not_allowed().await.into_response();
    }
    let limit = match (request.method(), request.uri().path()) {
        (&Method::POST, "/v1/heartbeat") => state.config.max_heartbeat_body,
        (&Method::POST, "/v1/heartbeats") => state.config.max_heartbeat_batch_body,
        (&Method::POST, "/v1/zigbee-topology") => fleet_protocol::zigbee_topology::MAX_REPORT_BYTES,
        (&Method::POST, path) if path.starts_with("/v1/") && !is_upload(path) => {
            MAX_JSON_BODY_BYTES
        }
        _ => return next.run(request).await,
    };
    if declared_length(request.headers()).is_some_and(|length| length > limit as u64) {
        return too_large(limit).into_response();
    }
    let (parts, body) = request.into_parts();
    match read_limited(body, limit).await {
        Ok(bytes) => {
            next.run(Request::from_parts(parts, Body::from(bytes)))
                .await
        }
        Err(error) => error.into_response(),
    }
}

async fn not_found() -> ApiError {
    ApiError::new(StatusCode::NOT_FOUND, "Not Found")
}

async fn method_not_allowed() -> ApiError {
    ApiError::new(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed")
}

async fn healthz() -> Response {
    json_response(StatusCode::OK, &serde_json::json!({"status": "ok"}))
}

pub fn router(state: AppState) -> Router {
    Router::new()
        .route("/healthz", get(healthz))
        .route("/ui", any(crate::ui::handle))
        .route("/ui/", any(crate::ui::handle))
        .route("/ui/{*rest}", any(crate::ui::handle))
        .route("/v1/zigbee-topology", post(device::zigbee_topology))
        .route("/v1/heartbeat", post(device::heartbeat))
        .route("/v1/heartbeats", post(device::heartbeats))
        .route("/v1/events/{apartment}", post(device::event))
        .route("/v1/commands", get(commands::stream))
        .route("/v1/commands/{id}/result", post(device::command_result))
        .route("/v1/commands/{id}/logs", post(device::log_excerpt))
        .route("/v1/commands/{id}/bundle", post(uploads::bundle))
        .route(
            "/v1/desired-state/result",
            post(device::desired_state_result),
        )
        .route("/v1/backups", post(uploads::backup))
        .route("/v1/device/age-recipient", post(uploads::age_recipient))
        .route("/v1/restore", get(uploads::restore))
        .route("/v1/restore/result", post(device::restore_result))
        .route("/v1/registration", post(registration::report))
        .route(
            "/v1/registration/{registration_id}/challenge",
            post(registration::challenge),
        )
        .route(
            "/v1/registration/{registration_id}/token",
            post(registration::token),
        )
        .route(
            "/v1/apartments/{apartment}/token-rotation/challenge",
            post(registration::rotation_challenge),
        )
        .route(
            "/v1/apartments/{apartment}/token-rotation/token",
            post(registration::rotation_token),
        )
        .merge(crate::maintenance::device::routes())
        .fallback(not_found)
        .method_not_allowed_fallback(method_not_allowed)
        .with_state(state.clone())
        .layer(middleware::from_fn_with_state(state, body_limits))
        .layer(middleware::from_fn(security_headers))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A proxy may add its own line instead of extending the one it was given.
    #[test]
    fn every_forwarded_line_counts() {
        let proxy: IpAddr = "10.0.0.2".parse().unwrap();
        let resolve = |lines: &[&[u8]]| {
            let mut headers = HeaderMap::new();
            for line in lines {
                headers.append("x-forwarded-for", HeaderValue::from_bytes(line).unwrap());
            }
            client_ip(&[(proxy, 32)], &headers, Some(proxy))
        };
        assert_eq!(resolve(&[b"198.51.100.1", b"203.0.113.5"]), "203.0.113.5");
        assert_eq!(resolve(&[b"203.0.113.5", b"10.0.0.2"]), "203.0.113.5");
        // A line that is no text is an unreadable entry, not an absent one.
        assert_eq!(resolve(&[b"198.51.100.1", b"\xff"]), "10.0.0.2");
    }
}
