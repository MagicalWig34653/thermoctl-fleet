//! A migrated database with two apartments, an in-process signer and fleet
//! server, and the helpers the maintenance tests share.

#![allow(dead_code)]

use std::sync::Arc;

use axum::Router;
use axum::http::StatusCode;
use axum::routing::post;
use ed25519_dalek::SigningKey;
use fleet_server::maintenance::client::SignerClient;
use fleet_server::maintenance::signer::{SigningService, router};
use fleet_server::maintenance::{Actor, PERMISSION};
use fleet_server::server::{Context, serve};
use fleet_server::settings::Env;
use fleet_server::store::Store;
use fleet_server::time::Micros;

use crate::common::{TestDb, seed_apartment};

pub const A: &str = "house7-a03";
pub const B: &str = "house9-b01";
pub const TOKEN_A: &str = "device-token-of-a";
pub const TOKEN_B: &str = "device-token-of-b";
pub const SIGNER_TOKEN: &str = "signer-bearer-of-the-tests-only";

pub async fn database() -> (TestDb, Store) {
    let db = TestDb::new().await;
    let store = db.store().await;
    seed_apartment(&store, A, TOKEN_A).await;
    seed_apartment(&store, B, TOKEN_B).await;
    (db, store)
}

pub fn actor(user_id: i64) -> Actor {
    Actor {
        user_id,
        username: format!("person{user_id}"),
        permissions: vec![PERMISSION.to_owned()],
        second_factor_confirmed: true,
    }
}

pub fn now() -> Micros {
    Micros::now()
}

pub fn key() -> SigningKey {
    SigningKey::from_bytes(&fleet_server::crypto::random_bytes::<32>().unwrap())
}

pub async fn listen(app: Router) -> String {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    format!("http://{address}")
}

pub struct Signer {
    pub client: SignerClient,
    pub url: String,
    pub key: SigningKey,
}

pub async fn signer(db: &TestDb, max_shell: i64, max_fix: i64) -> Signer {
    let key = key();
    let service = SigningService::new(
        key.clone(),
        SIGNER_TOKEN.to_owned(),
        db.dir.join("signer-audit.jsonl"),
        max_shell,
        max_fix,
    );
    let url = listen(router(Arc::new(service))).await;
    Signer {
        client: SignerClient::new(&url, SIGNER_TOKEN),
        url,
        key,
    }
}

/// A signer that answers every request the same way.
pub async fn fake_signer(status: StatusCode, body: String) -> SignerClient {
    let app = Router::new().route(
        "/v1/sign",
        post(move || {
            let body = body.clone();
            async move { (status, body) }
        }),
    );
    SignerClient::new(&listen(app).await, SIGNER_TOKEN)
}

pub async fn fleet(db: &TestDb) -> String {
    let env = Env::from_pairs([
        ("FLEET_DATABASE_URL", db.url.as_str()),
        (
            "FLEET_BACKUP_STORAGE_DIR",
            db.dir.join("b").to_str().unwrap(),
        ),
        (
            "FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR",
            db.dir.join("d").to_str().unwrap(),
        ),
    ]);
    let context = Context::connect(env).await.unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve(context, listener, std::future::pending()));
    format!("http://{address}")
}

/// Status and body of one request to the fleet server.
pub async fn http(
    method: &'static str,
    url: String,
    token: Option<&'static str>,
    body: Option<String>,
) -> (u16, String) {
    tokio::task::spawn_blocking(move || {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .build()
            .into();
        let authorization = token.map(|t| format!("Bearer {t}"));
        let response = if method == "GET" {
            let mut request = agent.get(&url);
            if let Some(value) = &authorization {
                request = request.header("Authorization", value);
            }
            request.call()
        } else {
            let mut request = agent.post(&url).content_type("application/json");
            if let Some(value) = &authorization {
                request = request.header("Authorization", value);
            }
            request.send(body.unwrap_or_default())
        };
        let mut response = response.unwrap();
        (
            response.status().as_u16(),
            response.body_mut().read_to_string().unwrap(),
        )
    })
    .await
    .unwrap()
}
