//! Registration with an Ed25519 key, and the token rotation after a tenant
//! change. No bearer token exists yet, so every route is throttled per
//! address, and failures look alike.

use axum::body::Body;
use axum::extract::{Path, Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::Response;
use fleet_protocol::registration::{
    MIN_NONCE_BYTES, decode_bytes, encode_bytes, verification_code_for,
};
use fleet_protocol::{RegistrationRequest, TokenRequest};
use serde_json::json;

use super::{
    ApiError, ApiResult, AppState, JsonBody, client_ip, empty, json_response, peer,
    require_old_token,
};
use crate::config::Throttle;
use crate::crypto;
use crate::store::RegistrationStatus;
use crate::time::Micros;

const NO_STORE: &str = "no-store";

fn no_store(mut response: Response) -> Response {
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static(NO_STORE));
    response
}

fn refusal(status: StatusCode, detail: &str) -> ApiError {
    ApiError::new(status, detail).header(header::CACHE_CONTROL, NO_STORE)
}

fn registration_failed() -> ApiError {
    refusal(StatusCode::BAD_REQUEST, "Registration failed.")
}

fn lookup_failed() -> ApiError {
    refusal(
        StatusCode::NOT_FOUND,
        "Unknown, invalid, or already completed registration.",
    )
}

fn rotation_failed() -> ApiError {
    refusal(
        StatusCode::NOT_FOUND,
        "Unknown apartment, or no token rotation pending.",
    )
}

/// One reserved attempt; `release` gives it back after a legitimate one.
struct Attempt<'a> {
    state: &'a AppState,
    ip: String,
    throttle: Throttle,
}

impl<'a> Attempt<'a> {
    async fn reserve(
        state: &'a AppState,
        ip: String,
        throttle: Throttle,
    ) -> Result<Self, ApiError> {
        let allowed = state
            .store
            .reserve_registration_throttle(&ip, throttle.purpose, Micros::now(), throttle.limits)
            .await?;
        if !allowed {
            return Err(refusal(
                StatusCode::TOO_MANY_REQUESTS,
                "Too many attempts. Please try again later.",
            ));
        }
        Ok(Self {
            state,
            ip,
            throttle,
        })
    }

    async fn release(self) -> Result<(), ApiError> {
        self.state
            .store
            .release_registration_throttle(&self.ip, self.throttle.purpose)
            .await?;
        Ok(())
    }
}

/// The parts of a request these routes need, taken apart once.
struct Caller {
    ip: String,
    headers: HeaderMap,
    body: Body,
}

fn caller(state: &AppState, request: Request) -> Caller {
    let ip = client_ip(
        state.config.trusted_proxies(),
        request.headers(),
        peer(&request),
    );
    let (parts, body) = request.into_parts();
    Caller {
        ip,
        headers: parts.headers,
        body,
    }
}

pub async fn report(State(state): State<AppState>, request: Request) -> ApiResult {
    let caller = caller(&state, request);
    let body = JsonBody::read(&caller.headers, caller.body).await?;
    let payload: RegistrationRequest = body.model()?;
    let attempt = Attempt::reserve(&state, caller.ip, state.config.register).await?;

    let key_is_good =
        decode_bytes(&payload.public_key).is_ok_and(|raw| crypto::public_key_is_acceptable(&raw));
    let recipient = payload.age_recipient.as_deref();
    if !key_is_good || recipient.is_some_and(|r| !crypto::is_age_recipient(r)) {
        return Err(registration_failed());
    }
    let verification_code =
        verification_code_for(&payload.public_key).map_err(|_| registration_failed())?;
    let store = &state.store;
    if !store
        .record_device_report(
            &payload.registration_code,
            &payload.public_key,
            &verification_code,
            Micros::now(),
        )
        .await?
    {
        return Err(registration_failed());
    }
    let device = store
        .device_for_registration_code(&payload.registration_code)
        .await?
        .ok_or_else(registration_failed)?;
    if let Some(recipient) = recipient
        && !store.set_device_age_recipient(&device, recipient).await?
    {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "This device already has a different age recipient on file.",
        ));
    }
    let external_id = store
        .assign_registration_external_id(&device)
        .await?
        .ok_or_else(registration_failed)?;
    attempt.release().await?;
    Ok(no_store(json_response(
        StatusCode::CREATED,
        &json!({ "registration_id": external_id }),
    )))
}

/// A fresh nonce and its stored hash.
fn new_nonce() -> Result<(String, String), ApiError> {
    let raw = crypto::random_bytes::<MIN_NONCE_BYTES>().map_err(ApiError::internal)?;
    let nonce = encode_bytes(&raw);
    let hash = crypto::hash_token(&nonce);
    Ok((nonce, hash))
}

/// The expiry goes out without offset, as the Python server sends it.
fn challenge_response(nonce: &str, expires_at: Micros) -> Response {
    no_store(json_response(
        StatusCode::OK,
        &json!({ "nonce": nonce, "expires_at": expires_at.isoformat_naive() }),
    ))
}

fn token_response(token: &str) -> Response {
    no_store(json_response(StatusCode::OK, &json!({ "token": token })))
}

pub async fn challenge(
    State(state): State<AppState>,
    Path(registration_id): Path<String>,
    request: Request,
) -> ApiResult {
    let caller = caller(&state, request);
    let attempt = Attempt::reserve(&state, caller.ip, state.config.challenge).await?;
    match state.store.registration_status(&registration_id).await? {
        None => Err(lookup_failed()),
        Some(RegistrationStatus::Pending) => {
            attempt.release().await?;
            let mut response = no_store(empty(StatusCode::ACCEPTED));
            response
                .headers_mut()
                .insert(header::RETRY_AFTER, HeaderValue::from_static("60"));
            Ok(response)
        }
        Some(RegistrationStatus::Confirmed) => {
            let (nonce, hash) = new_nonce()?;
            let expires_at = state
                .store
                .issue_token_challenge(&registration_id, &hash, Micros::now())
                .await?
                .ok_or_else(lookup_failed)?;
            attempt.release().await?;
            Ok(challenge_response(&nonce, expires_at))
        }
    }
}

/// The message a device signs: `domain\0subject\0nonce`.
fn signed(public_key: &str, signature: &str, domain: &str, subject: &str, nonce: &str) -> bool {
    let (Ok(key), Ok(signature)) = (decode_bytes(public_key), decode_bytes(signature)) else {
        return false;
    };
    let message = format!("thermoctl-fleet/{domain}/v1\0{subject}\0{nonce}");
    crypto::verify_signature(&key, &signature, message.as_bytes())
}

pub async fn token(
    State(state): State<AppState>,
    Path(registration_id): Path<String>,
    request: Request,
) -> ApiResult {
    let caller = caller(&state, request);
    let body = JsonBody::read(&caller.headers, caller.body).await?;
    let payload: TokenRequest = body.model()?;
    let attempt = Attempt::reserve(&state, caller.ip, state.config.token).await?;
    let registration = state
        .store
        .registration(&registration_id)
        .await?
        .filter(|r| r.confirmed && !r.invalidated && !r.token_issued)
        .ok_or_else(lookup_failed)?;
    let genuine = registration.public_key.is_some_and(|key| {
        signed(
            &key,
            &payload.signature,
            "token",
            &registration_id,
            &payload.nonce,
        )
    });
    if !genuine {
        return Err(lookup_failed());
    }
    let token = state
        .store
        .issue_device_token(&registration_id, &payload.nonce, Micros::now())
        .await?
        .ok_or_else(lookup_failed)?;
    attempt.release().await?;
    Ok(token_response(&token))
}

pub async fn rotation_challenge(
    State(state): State<AppState>,
    Path(apartment): Path<String>,
    request: Request,
) -> ApiResult {
    let caller = caller(&state, request);
    let attempt = Attempt::reserve(&state, caller.ip, state.config.rotation).await?;
    require_old_token(&state.store, &caller.headers, &apartment).await?;
    let (nonce, hash) = new_nonce()?;
    let expires_at = state
        .store
        .issue_token_rotation_challenge(&apartment, &hash, Micros::now())
        .await?
        .ok_or_else(rotation_failed)?;
    attempt.release().await?;
    Ok(challenge_response(&nonce, expires_at))
}

pub async fn rotation_token(
    State(state): State<AppState>,
    Path(apartment): Path<String>,
    request: Request,
) -> ApiResult {
    let caller = caller(&state, request);
    let body = JsonBody::read(&caller.headers, caller.body).await?;
    let payload: TokenRequest = body.model()?;
    let attempt = Attempt::reserve(&state, caller.ip, state.config.rotation).await?;
    require_old_token(&state.store, &caller.headers, &apartment).await?;
    let key = state
        .store
        .current_device_public_key(&apartment)
        .await?
        .ok_or_else(rotation_failed)?;
    if !signed(
        &key,
        &payload.signature,
        "token-rotation",
        &apartment,
        &payload.nonce,
    ) {
        return Err(rotation_failed());
    }
    let token = state
        .store
        .complete_token_rotation(&apartment, &payload.nonce, Micros::now())
        .await?
        .ok_or_else(rotation_failed)?;
    attempt.release().await?;
    Ok(token_response(&token))
}
