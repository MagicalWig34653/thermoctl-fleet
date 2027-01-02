//! The database layer on the migrated schema: revision check, transactions,
//! uniqueness, times and concurrent writers.

mod common;

use std::time::Duration;

use common::{TestDb, at, count, heartbeat, run, seed_apartment};
use fleet_server::db::{Database, DatabaseUrl};
use fleet_server::store::ThrottleLimits;

async fn refusal(db: &TestDb) -> String {
    let url = DatabaseUrl::parse(&db.url).unwrap();
    match Database::connect(&url).await {
        Ok(_) => panic!("the database was accepted"),
        Err(error) => error.to_string(),
    }
}

#[tokio::test]
async fn refuses_an_unknown_revision() {
    let db = TestDb::new().await;
    let store = db.store().await;
    run(
        &store,
        "UPDATE alembic_version SET version_num = '9999'",
        &[],
    )
    .await;
    assert_eq!(
        refusal(&db).await,
        "unknown schema revision \"9999\", this server expects \"0028\""
    );
    run(&store, "DELETE FROM alembic_version", &[]).await;
    assert!(refusal(&db).await.contains("unknown schema revision \"\""));
    run(&store, "DROP TABLE alembic_version", &[]).await;
    assert!(refusal(&db).await.contains("has to be migrated"));
    drop(store);
    db.close().await;
}

#[tokio::test]
async fn does_not_create_a_missing_sqlite_file() {
    let url = DatabaseUrl::parse("sqlite:////nonexistent/fleet.db").unwrap();
    assert!(Database::connect(&url).await.is_err());
}

#[tokio::test]
async fn a_dropped_transaction_leaves_nothing() {
    let db = TestDb::new().await;
    let database = db.database().await;
    let mut tx = database.begin().await.unwrap();
    tx.execute(
        "INSERT INTO fleet_settings (name, value) VALUES (?, ?)",
        &["a".into(), "b".into()],
    )
    .await
    .unwrap();
    drop(tx);
    let store = db.store().await;
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM fleet_settings").await,
        0
    );
    db.close().await;
}

#[tokio::test]
async fn times_keep_their_microseconds() {
    let db = TestDb::new().await;
    let store = db.store().await;
    seed_apartment(&store, "house7-a03", "token").await;
    let received = at("2026-10-04 17:46:00.000007");
    let beat = heartbeat("house7-a03", "2026-10-04T19:45:59.5+02:00");
    store
        .save_heartbeats("house7-a03", std::slice::from_ref(&beat), received)
        .await
        .unwrap();
    assert_eq!(
        store.latest_received_at("house7-a03").await.unwrap(),
        Some(received)
    );
    let latest = store.latest_heartbeat("house7-a03").await.unwrap().unwrap();
    assert_eq!(latest.received_at, received);
    assert!(!latest.outdated);
    // Times are stored as naive UTC.
    let row = store
        .database()
        .fetch_optional("SELECT sent_at FROM heartbeats", &[])
        .await
        .unwrap()
        .unwrap();
    assert_eq!(row.time(0).unwrap(), at("2026-10-04 17:45:59.500000"));
    db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn concurrent_servers_store_a_heartbeat_once() {
    let db = TestDb::new().await;
    seed_apartment(&db.store().await, "house7-a03", "token").await;
    let beats: Vec<_> = (0..20)
        .map(|i| heartbeat("house7-a03", &format!("2026-10-04T10:00:{i:02}Z")))
        .collect();
    let mut tasks = tokio::task::JoinSet::new();
    for _ in 0..4 {
        let (store, beats) = (db.store().await, beats.clone());
        tasks.spawn(async move {
            store
                .save_heartbeats("house7-a03", &beats, at("2026-10-04 10:01:00.000000"))
                .await
        });
    }
    while let Some(result) = tasks.join_next().await {
        result.unwrap().unwrap();
    }
    let store = db.store().await;
    assert_eq!(count(&store, "SELECT COUNT(*) FROM heartbeats").await, 20);
    db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn only_one_of_concurrent_runs_opens_an_alarm() {
    let db = TestDb::new().await;
    seed_apartment(&db.store().await, "house7-a03", "token").await;
    let mut tasks = tokio::task::JoinSet::new();
    for _ in 0..8 {
        let store = db.store().await;
        tasks.spawn(async move {
            store
                .raise_alarm(
                    "house7-a03",
                    "not_reporting",
                    "high",
                    at("2026-10-04 10:00:00.000000"),
                )
                .await
                .unwrap()
                .is_some()
        });
    }
    let mut opened = 0;
    while let Some(result) = tasks.join_next().await {
        opened += usize::from(result.unwrap());
    }
    assert_eq!(opened, 1);
    let store = db.store().await;
    assert_eq!(count(&store, "SELECT COUNT(*) FROM alarms").await, 1);

    // Once cleared, the next outage gets its own row.
    let alarm = store
        .latest_alarm("house7-a03", "not_reporting")
        .await
        .unwrap()
        .unwrap();
    store
        .clear_alarm(alarm.id, at("2026-10-04 11:00:00.000000"))
        .await
        .unwrap();
    let again = store
        .raise_alarm(
            "house7-a03",
            "not_reporting",
            "high",
            at("2026-10-04 12:00:00.000000"),
        )
        .await
        .unwrap();
    assert!(again.is_some());
    db.close().await;
}

#[tokio::test]
async fn a_given_back_attempt_does_not_lift_a_running_block() {
    let db = TestDb::new().await;
    let store = db.store().await;
    let limits = ThrottleLimits {
        threshold: 2,
        window: Duration::from_secs(900),
        duration: Duration::from_secs(900),
    };
    let now = at("2026-10-04 12:00:00");
    for allowed in [true, true, false] {
        let got = store
            .reserve_login_attempt("203.0.113.9", now, limits)
            .await;
        assert_eq!(got.unwrap(), allowed);
    }
    // One of the first two turns out to be a success while the block runs.
    store.release_login_attempt("203.0.113.9").await.unwrap();
    let got = store
        .reserve_login_attempt("203.0.113.9", now, limits)
        .await;
    assert!(!got.unwrap());
    // The block ends on its own; then a new window starts.
    let later = at("2026-10-04 12:15:01");
    let got = store
        .reserve_login_attempt("203.0.113.9", later, limits)
        .await;
    assert!(got.unwrap());
    drop(store);
    db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn concurrent_attempts_cannot_pass_the_throttle() {
    let db = TestDb::new().await;
    let limits = ThrottleLimits {
        threshold: 5,
        window: Duration::from_secs(900),
        duration: Duration::from_secs(900),
    };
    let now = at("2026-10-04 10:00:00.000000");
    let mut tasks = tokio::task::JoinSet::new();
    for _ in 0..16 {
        let store = db.store().await;
        tasks.spawn(async move {
            store
                .reserve_registration_throttle("192.0.2.1", "token", now, limits)
                .await
                .unwrap()
        });
    }
    let mut allowed = 0;
    while let Some(result) = tasks.join_next().await {
        allowed += usize::from(result.unwrap());
    }
    assert_eq!(allowed, 5);
    // A success given back lowers the count, but the block runs on.
    let store = db.store().await;
    store
        .release_registration_throttle("192.0.2.1", "token")
        .await
        .unwrap();
    let again = store
        .reserve_registration_throttle("192.0.2.1", "token", now, limits)
        .await
        .unwrap();
    assert!(!again);
    db.close().await;
}

#[tokio::test]
async fn a_code_step_is_taken_once() {
    let db = TestDb::new().await;
    let store = db.store().await;
    run(
        &store,
        "INSERT INTO ui_roles (id, name, created_at) \
         VALUES (70, 'r', '2026-01-01 00:00:00.000000')",
        &[],
    )
    .await;
    run(
        &store,
        "INSERT INTO ui_users (id, username, password_hash, totp_secret, failed_attempts, \
         created_at, role_id) VALUES (70, 'u', 'h', 's', 0, '2026-01-01 00:00:00.000000', 70)",
        &[],
    )
    .await;
    let take = |step| store.record_totp_success(70, step, "s", |_| false);
    assert!(take(100).await.unwrap());
    assert!(!take(100).await.unwrap(), "the same step again");
    assert!(!take(99).await.unwrap(), "an earlier step");
    assert!(take(101).await.unwrap());
    drop(store);
    db.close().await;
}
