//! Cases of the background jobs that the Python server cannot be asked about
//! with the same injected fault.

mod common;

use common::{TestDb, at, count, run, seed_apartment};
use fleet_server::blobs::BlobRoot;
use fleet_server::jobs::backup_retention;
use fleet_server::rollout::advance_rollout;
use fleet_server::settings::{Env, retention_periods};
use fleet_server::store::StartRefused;

/// A service name from a newer Python server ends the step; it never writes
/// a revision that changes nothing.
#[tokio::test]
async fn a_rollout_of_an_unknown_service_writes_nothing() {
    let db = TestDb::new().await;
    let store = db.store().await;
    seed_apartment(&store, "house7-a03", "token").await;
    let service = serde_json::json!({
        "image": "x/y", "version": "1.0.0", "digest": format!("sha256:{}", "a".repeat(64)),
    });
    let state = serde_json::json!({
        "revision": 1,
        "services": {
            "thermoctl": service, "agent": service,
            "zigbee2mqtt": service, "mosquitto": service,
        },
        "window": {"from_": "02:00", "until": "04:00", "not_below_outdoor_temp_c": -5},
    })
    .to_string();
    let now = at("2026-10-04 10:00:00.000000");
    run(
        &store,
        "INSERT INTO desired_states (apartment_id, revision, state_json, created_at, \
         created_by, reason) VALUES ('house7-a03', 1, ?, ?, 'ui', 'test')",
        &[state.as_str().into(), now.into()],
    )
    .await;
    run(
        &store,
        "INSERT INTO rollouts (id, service, version, digest, stagger_hours, timeout_hours, \
         state, created_at, created_by, reason) \
         VALUES ('r', 'newservice', '2.0.0', 'sha256:b', 1, 1, 'running', ?, 'ui', 'test')",
        &[now.into()],
    )
    .await;
    run(
        &store,
        "INSERT INTO rollout_apartments (rollout_id, apartment_id, position, is_pilot, status) \
         VALUES ('r', 'house7-a03', 0, ?, 'queued')",
        &[true.into()],
    )
    .await;

    let error = advance_rollout(&store, "r", now).await.unwrap_err();
    assert!(error.to_string().contains("unknown service"), "{error}");
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM desired_states").await,
        1
    );
    assert_eq!(
        count(
            &store,
            "SELECT COUNT(*) FROM rollout_apartments WHERE status = 'queued'"
        )
        .await,
        1
    );
    db.close().await;
}

#[tokio::test]
async fn external_backups_are_pruned_when_apartment_retention_fails() {
    let db = TestDb::new().await;
    let store = db.store().await;
    let early = at("2026-10-04 01:00:00.000000");
    run(
        &store,
        "INSERT INTO external_instances (id, name, created_at) VALUES (1, 'other', ?)",
        &[early.into()],
    )
    .await;
    for (id, created_at) in [("early", early), ("late", at("2026-10-04 23:00:00.000000"))] {
        run(
            &store,
            "INSERT INTO external_backups (backup_id, instance_id, created_at, size_bytes, \
             content_hash, storage_path) VALUES (?, 1, ?, 1, 'h', ?)",
            &[id.into(), created_at.into(), id.into()],
        )
        .await;
    }
    run(&store, "ALTER TABLE backups RENAME TO backups_gone", &[]).await;

    let root = BlobRoot(db.dir.clone());
    assert!(backup_retention(&store, &root).await.is_err());
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM external_backups").await,
        1
    );
    db.close().await;
}

#[tokio::test]
async fn a_retention_outside_the_range_deletes_nothing() {
    let db = TestDb::new().await;
    let store = db.store().await;
    for wrong in ["0", "-1", "3651", "many"] {
        let env = Env::from_pairs([("FLEET_RETENTION_HEARTBEAT_DAYS", wrong)]);
        assert!(retention_periods(&store, &env).await.is_err(), "{wrong}");
    }
    let env = Env::from_pairs([("FLEET_RETENTION_HEARTBEAT_DAYS", "3650")]);
    assert!(retention_periods(&store, &env).await.is_ok());
    db.close().await;
}

/// Two servers on one database: the slower one neither starts nor stops anything.
#[tokio::test]
async fn a_finished_apartment_is_left_alone() {
    let db = TestDb::new().await;
    let store = db.store().await;
    seed_apartment(&store, "house7-a03", "token").await;
    let now = at("2026-10-04 10:00:00.000000");
    run(
        &store,
        "INSERT INTO rollouts (id, service, version, digest, stagger_hours, timeout_hours, \
         state, created_at, created_by, reason) \
         VALUES ('r', 'agent', '2.0.0', 'sha256:b', 1, 1, 'running', ?, 'ui', 'test')",
        &[now.into()],
    )
    .await;
    run(
        &store,
        "INSERT INTO rollout_apartments (rollout_id, apartment_id, position, is_pilot, status) \
         VALUES ('r', 'house7-a03', 0, ?, 'converged')",
        &[true.into()],
    )
    .await;
    let service = serde_json::json!({
        "image": "x/y", "version": "1.0.0", "digest": format!("sha256:{}", "a".repeat(64)),
    });
    let state = serde_json::from_value(serde_json::json!({
        "revision": 1,
        "services": {
            "thermoctl": service, "agent": service,
            "zigbee2mqtt": service, "mosquitto": service,
        },
        "window": {"from_": "02:00", "until": "04:00", "not_below_outdoor_temp_c": -5},
    }))
    .unwrap();
    let started = store
        .start_rollout_apartment("r", "house7-a03", state, "test", now)
        .await;
    assert!(matches!(started, Err(StartRefused::NotQueued)));
    store
        .stop_rollout_at_apartment("r", "house7-a03", "timed_out", "late", "late")
        .await
        .unwrap();
    for sql in [
        "SELECT COUNT(*) FROM rollout_apartments WHERE status = 'converged'",
        "SELECT COUNT(*) FROM rollouts WHERE state = 'running'",
    ] {
        assert_eq!(count(&store, sql).await, 1, "{sql}");
    }
    db.close().await;
}
