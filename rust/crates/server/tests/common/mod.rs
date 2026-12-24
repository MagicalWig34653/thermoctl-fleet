//! A migrated database per test. SQLite from the committed schema; with
//! `FLEET_TEST_DATABASE_URL` (a server URL without a database name, as in
//! `tests/server_database.py`) a fresh database on that server, migrated by
//! the Python service (`FLEET_TEST_PYTHON`).

#![allow(dead_code)]

use std::path::{Path, PathBuf};
use std::process::Command;

use fleet_server::crypto;
use fleet_server::db::{Arg, Database, DatabaseUrl};
use fleet_server::store::Store;
use fleet_server::time::Micros;
use sqlx::{AssertSqlSafe, Connection, Executor};

pub struct TestDb {
    pub url: String,
    pub dir: PathBuf,
    server_database: Option<(String, String)>,
}

fn unique() -> String {
    crypto::hex(&crypto::random_bytes::<12>().unwrap())
}

async fn admin(server: &str, sql: String) {
    let url = DatabaseUrl::parse(server).unwrap().server_url();
    if url.starts_with("postgres") {
        let mut connection = sqlx::PgConnection::connect(&url).await.unwrap();
        connection
            .execute(sqlx::raw_sql(AssertSqlSafe(sql)))
            .await
            .unwrap();
    } else {
        let mut connection = sqlx::MySqlConnection::connect(&url).await.unwrap();
        connection
            .execute(sqlx::raw_sql(AssertSqlSafe(sql)))
            .await
            .unwrap();
    }
}

/// The server URL with `name` as its database.
fn with_database(server: &str, name: &str) -> String {
    let (base, query) = server.split_once('?').unwrap_or((server, ""));
    let authority = base.find("://").unwrap() + 3;
    let end = base[authority..]
        .find('/')
        .map_or(base.len(), |i| authority + i);
    let separator = if query.is_empty() { "" } else { "?" };
    format!("{}/{name}{separator}{query}", &base[..end])
}

impl TestDb {
    pub async fn new() -> Self {
        let dir = std::env::temp_dir().join(format!("fleet-test-{}", unique()));
        std::fs::create_dir_all(&dir).unwrap();
        match std::env::var("FLEET_TEST_DATABASE_URL")
            .ok()
            .filter(|v| !v.is_empty())
        {
            None => {
                let path = dir.join("fleet.db");
                let options = sqlx::sqlite::SqliteConnectOptions::new()
                    .filename(&path)
                    .create_if_missing(true)
                    .foreign_keys(false);
                let mut connection = sqlx::SqliteConnection::connect_with(&options)
                    .await
                    .unwrap();
                connection
                    .execute(sqlx::raw_sql(include_str!("../schema.sql")))
                    .await
                    .unwrap();
                connection.close().await.unwrap();
                Self {
                    url: format!("sqlite:///{}", path.display()),
                    dir,
                    server_database: None,
                }
            }
            Some(server) => {
                let name = format!("ft_{}", unique());
                let create = if server.starts_with("postgres") {
                    format!("CREATE DATABASE {name} ENCODING 'UTF8'")
                } else {
                    format!(
                        "CREATE DATABASE {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                    )
                };
                admin(&server, create).await;
                let url = with_database(&server, &name);
                let python =
                    std::env::var("FLEET_TEST_PYTHON").unwrap_or_else(|_| "python".to_owned());
                let tool = Path::new(env!("CARGO_MANIFEST_DIR")).join("tools/schema.py");
                let status = Command::new(python)
                    .arg(tool)
                    .args(["--upgrade", &url])
                    .status()
                    .unwrap();
                assert!(status.success(), "migrating the test database failed");
                Self {
                    url,
                    dir,
                    server_database: Some((server, name)),
                }
            }
        }
    }

    pub async fn database(&self) -> Database {
        Database::connect(&DatabaseUrl::parse(&self.url).unwrap())
            .await
            .unwrap()
    }

    pub async fn store(&self) -> Store {
        Store::new(self.database().await)
    }

    /// Drops the server database; SQLite files go with the directory.
    pub async fn close(self) {
        if let Some((server, name)) = &self.server_database {
            let force = if server.starts_with("postgres") {
                " WITH (FORCE)"
            } else {
                ""
            };
            admin(server, format!("DROP DATABASE IF EXISTS {name}{force}")).await;
        }
    }
}

impl Drop for TestDb {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

pub async fn run(store: &Store, sql: &str, args: &[Arg]) {
    store.database().execute(sql, args).await.unwrap();
}

pub async fn count(store: &Store, sql: &str) -> i64 {
    store
        .database()
        .fetch_optional(sql, &[])
        .await
        .unwrap()
        .unwrap()
        .int(0)
        .unwrap()
}

pub fn at(text: &str) -> Micros {
    Micros::from_sql_text(text).unwrap()
}

/// A property with one apartment in operation.
pub async fn seed_apartment(store: &Store, apartment: &str, token: &str) {
    if count(store, "SELECT COUNT(*) FROM properties").await == 0 {
        run(
            store,
            "INSERT INTO properties (name, address) VALUES (?, ?)",
            &["Parkallee 3".into(), "Parkallee 3".into()],
        )
        .await;
    }
    let property = count(store, "SELECT MIN(id) FROM properties").await;
    run(
        store,
        "INSERT INTO apartments (id, token_hash, property_id, label, state, heating_circuits, \
         pilot_mode) VALUES (?, ?, ?, ?, ?, ?, ?)",
        &[
            apartment.into(),
            crypto::hash_token(token).into(),
            property.into(),
            "Wohnung 02".into(),
            "occupied".into(),
            1_i64.into(),
            false.into(),
        ],
    )
    .await;
}

pub fn heartbeat(apartment: &str, sent_at: &str) -> fleet_protocol::Heartbeat {
    serde_json::from_value(serde_json::json!({
        "protocol_version": fleet_protocol::PROTOCOL_VERSION,
        "apartment": apartment,
        "sent_at": sent_at,
        "agent": "1.0.0",
        "thermoctl": {"version": "1.0.0", "reachable": true, "mode": "active"},
        "control": {
            "last_decision": sent_at,
            "zones": 3,
            "zones_with_heat_demand": 1,
            "zones_without_reading": 0,
        },
        "devices": null,
        "system": {"disk_free_percent": 50},
        "open_faults": [],
        "fleet_path": null,
        "storage": null,
    }))
    .unwrap()
}
