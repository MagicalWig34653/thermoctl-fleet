//! Test harness for `tests/parity/test_maintenance.py`, never part of a
//! release: the device API of the server plus the not yet mounted maintenance
//! functions over HTTP, on 127.0.0.1. The `/driver` routes take the signed-in
//! person from the request instead of a login, so this must not be deployed.

use std::sync::Arc;

use axum::Router;
use axum::body::Bytes;
use axum::extract::{Path, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::post;
use fleet_server::api::{AppState, Inner, router};
use fleet_server::config::ServerConfig;
use fleet_server::maintenance::Actor;
use fleet_server::maintenance::client::SignerClient;
use fleet_server::maintenance::mcp::{Denied, Mcp, McpAccount, Reply, authorize, token_user};
use fleet_server::maintenance::rules::{self, GrantForm, RuleError};
use fleet_server::server::Context;
use fleet_server::settings::Env;
use fleet_server::store::Store;
use fleet_server::time::Micros;
use serde_json::{Value, json};

struct Driver {
    store: Store,
    signer: Option<SignerClient>,
    mcp: Mcp,
}

/// What login will provide: the account with its role's permissions.
async fn account(store: &Store, user_id: i64) -> Option<McpAccount> {
    let row = store
        .database()
        .fetch_optional(
            "SELECT username, role_id, locked_until FROM ui_users WHERE id = ?",
            &[user_id.into()],
        )
        .await
        .ok()??;
    let permissions = store
        .database()
        .fetch_all(
            "SELECT permission FROM ui_role_permissions WHERE role_id = ?",
            &[row.int(1).ok()?.into()],
        )
        .await
        .ok()?
        .iter()
        .filter_map(|p| p.text(0).ok())
        .collect();
    Some(McpAccount {
        actor: Actor {
            user_id,
            username: row.text(0).ok()?,
            permissions,
            second_factor_confirmed: false,
        },
        locked_until: row.opt_time(2).ok()?,
    })
}

fn refusal(denied: Denied) -> Response {
    let status = StatusCode::from_u16(denied.status()).unwrap_or(StatusCode::FORBIDDEN);
    let mut response = (status, json!({"detail": denied.detail()}).to_string()).into_response();
    if let Some(Ok(value)) = denied.www_authenticate().map(|v| HeaderValue::from_str(&v)) {
        response
            .headers_mut()
            .insert(header::WWW_AUTHENTICATE, value);
    }
    response
}

fn failed(cause: impl std::fmt::Display) -> Response {
    tracing::error!(%cause, "driver request failed");
    StatusCode::INTERNAL_SERVER_ERROR.into_response()
}

async fn mcp(State(driver): State<Arc<Driver>>, headers: HeaderMap, body: Bytes) -> Response {
    let authorization = headers
        .get(header::AUTHORIZATION)
        .map(HeaderValue::as_bytes);
    let user = match token_user(&driver.store, authorization, Micros::now()).await {
        Ok(user) => user,
        Err(error) => return failed(error),
    };
    let found = match user {
        Some(user) => account(&driver.store, user).await,
        None => None,
    };
    let person = match authorize(found, Micros::now()) {
        Ok(person) => person,
        Err(denied) => return refusal(denied),
    };
    match driver.mcp.handle(&person, &body).await {
        Ok(Reply::Json(value)) => value.to_string().into_response(),
        Ok(Reply::Accepted) => StatusCode::ACCEPTED.into_response(),
        Err(error) => failed(error),
    }
}

fn outcome<T>(result: Result<T, RuleError>, done: impl FnOnce(T) -> Value) -> Value {
    match result {
        Ok(value) => done(value),
        Err(RuleError::Refused { message, .. }) => json!({"status": 400, "message": message}),
        Err(RuleError::MissingPermission) => json!({"status": 403}),
        Err(RuleError::SecondFactorRequired) => json!({"status": 400, "second_factor": true}),
        Err(_) => json!({"status": 500}),
    }
}

async fn action(
    State(driver): State<Arc<Driver>>,
    Path(name): Path<String>,
    body: Bytes,
) -> Response {
    let Ok(request) = serde_json::from_slice::<Value>(&body) else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    let text = |key: &str| request[key].as_str().unwrap_or_default();
    let number = |key: &str| request[key].as_i64().unwrap_or_default();
    let Some(found) = account(&driver.store, number("user_id")).await else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    let mut actor = found.actor;
    actor.second_factor_confirmed = request["second_factor"].as_bool().unwrap_or(false);
    let (store, now) = (&driver.store, Micros::now());
    let answer = match name.as_str() {
        "grant" => {
            let form = GrantForm {
                apartment_id: text("apartment_id"),
                reason: text("reason"),
                hours: text("hours"),
                kind: text("kind"),
            };
            match rules::issue_from_form(store, driver.signer.as_ref(), &actor, form, now).await {
                Ok(grant) => json!({"status": 303, "grant_id": grant.grant_id}),
                Err(refusal) => json!({"status": refusal.status, "message": refusal.message,
                    "field": refusal.field}),
            }
        }
        "revoke" => outcome(
            rules::revoke_grant(store, &actor, text("grant_id"), now).await,
            |done| json!({"status": if done { 303 } else { 404 }}),
        ),
        "token" => outcome(
            rules::create_token(store, &actor, now, rules::DEFAULT_TOKEN_DAYS).await,
            |(raw, _)| json!({"status": 200, "token": raw}),
        ),
        "token-revoke" => outcome(
            rules::revoke_token(store, &actor, number("token_id"), now).await,
            |done| json!({"status": if done { 303 } else { 404 }}),
        ),
        _ => return StatusCode::NOT_FOUND.into_response(),
    };
    answer.to_string().into_response()
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .init();
    let port: u16 = std::env::args().nth(1).ok_or("usage: PORT")?.parse()?;
    let env = Env::from_process();
    let context = Context::connect(env).await?;
    let (_stop, stopped) = tokio::sync::watch::channel(false);
    let state = AppState::new(Inner {
        // Nobody logs in through the driver.
        unknown_name_hash: String::new(),
        env: context.env.clone(),
        store: context.store.clone(),
        config: ServerConfig::from_env(&context.env)?,
        backups: context.backups,
        bundles: context.bundles,
        shutdown: stopped,
    });
    let driver = Arc::new(Driver {
        store: context.store.clone(),
        signer: SignerClient::from_env(),
        mcp: Mcp::from_env(context.store),
    });
    let routes = Router::new()
        .route("/mcp/maintenance", post(mcp))
        .route("/driver/{name}", post(action))
        .with_state(driver);
    let listener = tokio::net::TcpListener::bind(("127.0.0.1", port)).await?;
    axum::serve(listener, router(state).merge(routes)).await?;
    Ok(())
}
