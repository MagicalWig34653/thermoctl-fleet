//! The two device routes and the stream event: authorization by device token,
//! one gateway's requests only, delivery and answers.

mod common;
mod maintenance_support;

use std::time::Duration;

use common::{count, run};
use fleet_server::maintenance::rules::{self, GrantWish, create_grant};
use fleet_server::store::Store;
use fleet_server::time::Micros;
use maintenance_support::*;

async fn revocation(db: &common::TestDb, store: &Store) -> String {
    let signer = signer(db, 4, 4).await;
    let wish = GrantWish {
        apartment_id: A,
        reason: "r",
        hours: 1.0,
        shell: false,
        probe: false,
    };
    let grant = create_grant(store, &signer.client, &actor(1), wish, now())
        .await
        .unwrap();
    assert!(
        rules::revoke_grant(store, &actor(1), &grant.grant_id, now())
            .await
            .unwrap()
    );
    let body = store
        .database()
        .fetch_optional("SELECT request_id FROM maintenance_requests", &[])
        .await
        .unwrap()
        .unwrap();
    body.text(0).unwrap()
}

fn answer(request_id: &str) -> String {
    format!(r#"{{"request_id":"{request_id}","ok":true}}"#)
}

#[tokio::test]
async fn a_gateway_sees_and_answers_only_its_own_requests() {
    let (db, store) = database().await;
    let id = revocation(&db, &store).await;
    let base = fleet(&db).await;
    let poll = format!("{base}/v1/maintenance/requests");
    let results = format!("{base}/v1/maintenance/results");

    for (token, status) in [(None, 401), (Some("nobody"), 403)] {
        assert_eq!(http("GET", poll.clone(), token, None).await.0, status);
        assert_eq!(
            http("POST", results.clone(), token, Some(answer(&id)))
                .await
                .0,
            status
        );
    }
    assert_eq!(
        http("GET", poll.clone(), Some(TOKEN_B), None).await,
        (200, "[]".into())
    );
    let (status, body) = http("POST", results.clone(), Some(TOKEN_B), Some(answer(&id))).await;
    assert_eq!(
        (status, body.as_str()),
        (404, r#"{"detail":"Unknown maintenance request."}"#)
    );
    let unknown = answer(&"0".repeat(32));
    assert_eq!(
        http("POST", results.clone(), Some(TOKEN_A), Some(unknown))
            .await
            .0,
        404
    );
    for bad in ["{", r#"{"request_id":"x","ok":true}"#, "[]"] {
        assert_eq!(
            http("POST", results.clone(), Some(TOKEN_A), Some(bad.into()))
                .await
                .0,
            422,
            "{bad}"
        );
    }
    let answered = "SELECT COUNT(*) FROM maintenance_requests WHERE result_at IS NOT NULL";
    assert_eq!(count(&store, answered).await, 0);

    // The poll repeats an unanswered request and marks it delivered once.
    let (_, first) = http("GET", poll.clone(), Some(TOKEN_A), None).await;
    assert!(first.contains(&id), "{first}");
    let marked = store
        .database()
        .fetch_optional("SELECT delivered_at FROM maintenance_requests", &[])
        .await
        .unwrap()
        .unwrap()
        .time(0)
        .unwrap();
    assert_eq!(
        http("GET", poll.clone(), Some(TOKEN_A), None).await.1,
        first
    );
    let again = store
        .database()
        .fetch_optional("SELECT delivered_at FROM maintenance_requests", &[])
        .await
        .unwrap()
        .unwrap()
        .time(0)
        .unwrap();
    assert_eq!(marked, again);

    assert_eq!(
        http("POST", results.clone(), Some(TOKEN_A), Some(answer(&id))).await,
        (204, String::new())
    );
    assert_eq!(http("GET", poll, Some(TOKEN_A), None).await.1, "[]");
    // A second answer is accepted and dropped.
    let second = format!(r#"{{"request_id":"{id}","ok":false,"rejection":"tool_failed"}}"#);
    assert_eq!(
        http("POST", results, Some(TOKEN_A), Some(second)).await.0,
        204
    );
    let stored = store.maintenance_result_json(&id).await.unwrap().unwrap();
    assert_eq!(
        stored,
        format!(r#"{{"request_id":"{id}","ok":true,"tool":null,"rejection":null,"output":null}}"#)
    );
    db.close().await;
}

#[tokio::test]
async fn an_expired_request_is_not_delivered() {
    let (db, store) = database().await;
    revocation(&db, &store).await;
    let row = store
        .database()
        .fetch_optional("SELECT expires_at FROM maintenance_requests", &[])
        .await
        .unwrap()
        .unwrap();
    let expires = row.time(0).unwrap();
    let pending = async |at: Micros| {
        fleet_server::maintenance::device::pending(&store, A, at)
            .await
            .unwrap()
            .len()
    };
    assert_eq!(pending(Micros(expires.0 - 1)).await, 1);
    assert_eq!(pending(expires).await, 0);
    assert_eq!(pending(Micros(expires.0 + 1)).await, 0);
    run(&store, "UPDATE maintenance_requests SET body = '{}'", &[]).await;
    assert!(
        fleet_server::maintenance::device::pending(&store, A, now())
            .await
            .is_err()
    );
    db.close().await;
}

#[tokio::test]
async fn the_stream_carries_each_request_once_and_only_to_its_gateway() {
    let (db, store) = database().await;
    let id = revocation(&db, &store).await;
    let base = fleet(&db).await;
    let read = async |token: &'static str| {
        let url = format!("{base}/v1/commands");
        tokio::task::spawn_blocking(move || {
            use std::io::Read;
            let agent: ureq::Agent = ureq::Agent::config_builder()
                .timeout_global(Some(Duration::from_millis(3500)))
                .build()
                .into();
            let mut response = agent
                .get(&url)
                .header("Authorization", &format!("Bearer {token}"))
                .call()
                .unwrap();
            let mut reader = response.body_mut().as_reader();
            let (mut all, mut chunk) = (Vec::new(), [0; 4096]);
            while let Ok(n @ 1..) = reader.read(&mut chunk) {
                all.extend_from_slice(&chunk[..n]);
            }
            String::from_utf8(all).unwrap()
        })
        .await
        .unwrap()
    };
    let (own, other) = tokio::join!(read(TOKEN_A), read(TOKEN_B));
    assert_eq!(own.matches("event: maintenance").count(), 1, "{own}");
    assert!(own.contains(&id) && own.contains("retry: 5000"), "{own}");
    assert!(!other.contains("event: maintenance"), "{other}");
    db.close().await;
}

/// Free text belongs to the shell alone: an answer of another kind than the request
/// counts as a failed tool, and nothing of it is kept.
#[tokio::test]
async fn an_answer_of_another_kind_is_a_failed_tool() {
    let (db, store) = database().await;
    let signer = signer(&db, 4, 4).await;
    let wish = GrantWish {
        apartment_id: A,
        reason: "r",
        hours: 1.0,
        shell: false,
        probe: false,
    };
    let grant = create_grant(&store, &signer.client, &actor(1), wish, now())
        .await
        .unwrap();
    let id = "a".repeat(32);
    let expires = Micros(now().0 + 60_000_000);
    let body = serde_json::json!({
        "request_id": id,
        "expires_at": expires.isoformat_utc(),
        "tool": "services",
        "grant": {"payload": grant.signed.payload, "signature": grant.signed.signature},
    });
    store
        .insert_maintenance_request(&id, A, &body.to_string(), now(), expires)
        .await
        .unwrap();
    let answer = format!(
        r#"{{"request_id":"{id}","ok":true,"tool":"services","output":{{"kind":"shell","exit_code":0,"timed_out":false,"truncated":false,"duration_ms":1,"output":"free text"}}}}"#
    );
    let results = format!("{}/v1/maintenance/results", fleet(&db).await);
    assert_eq!(
        http("POST", results, Some(TOKEN_A), Some(answer)).await.0,
        204
    );
    assert_eq!(
        store.maintenance_result_json(&id).await.unwrap().unwrap(),
        format!(
            r#"{{"request_id":"{id}","ok":false,"tool":"services","rejection":"tool_failed","output":null}}"#
        )
    );
    assert!(fleet_server::maintenance::outputs::take(&id).is_none());
    db.close().await;
}
