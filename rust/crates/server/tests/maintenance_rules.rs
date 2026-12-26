//! Who may ask for what, and what is written when they may.

mod common;
mod maintenance_support;

use axum::http::StatusCode;
use common::{count, run};
use fleet_protocol::maintenance::ToolClass;
use fleet_server::maintenance::client::{SignError, SignerClient};
use fleet_server::maintenance::rules::{
    self, GrantForm, GrantWish, RuleError, active_grant, create_grant, issue_from_form,
    list_active_grants,
};
use fleet_server::store::{NewGrant, Store};
use fleet_server::time::Micros;
use maintenance_support::*;

fn wish(hours: f64) -> GrantWish<'static> {
    GrantWish {
        apartment_id: A,
        reason: "Zigbee-Netz instabil",
        hours,
        shell: false,
        probe: false,
    }
}

async fn nothing_written(store: &Store) {
    for table in [
        "maintenance_grants",
        "maintenance_requests",
        "maintenance_audit",
    ] {
        let sql = format!("SELECT COUNT(*) FROM {table}");
        assert_eq!(count(store, &sql).await, 0, "{table}");
    }
}

fn message(error: RuleError) -> (&'static str, Option<&'static str>) {
    match error {
        RuleError::Refused { message, field } => (message, field),
        other => panic!("not a refusal: {other:?}"),
    }
}

#[tokio::test]
async fn refusals_write_nothing() {
    let (db, store) = database().await;
    let signer = signer(&db, 4, 4).await;
    let person = actor(1);
    let day = "Eine Freigabe dauert höchstens 24 Stunden.";
    let cases: Vec<(GrantWish<'static>, &str, Option<&str>)> = vec![
        (
            GrantWish {
                reason: " \u{1c}\n ",
                ..wish(1.0)
            },
            "Bitte einen Grund angeben.",
            Some("reason"),
        ),
        (
            GrantWish {
                shell: true,
                probe: true,
                ..wish(1.0)
            },
            "„Befehle ausführen“ wird nur allein freigegeben.",
            None,
        ),
        (wish(24.000_001), day, Some("hours")),
        (wish(0.0), day, Some("hours")),
        (wish(-1.0), day, Some("hours")),
        (wish(1e-12), day, Some("hours")),
        (wish(f64::NAN), day, Some("hours")),
        (wish(f64::INFINITY), day, Some("hours")),
        (
            GrantWish {
                shell: true,
                ..wish(1.000_001)
            },
            "Die Freigabe „Befehle ausführen“ dauert höchstens 1 Stunde.",
            Some("hours"),
        ),
        (
            GrantWish {
                probe: true,
                ..wish(1.000_001)
            },
            "Eine Stellproben-Freigabe dauert höchstens 1 Stunde.",
            Some("hours"),
        ),
        (
            GrantWish {
                apartment_id: "nowhere",
                ..wish(1.0)
            },
            "Unbekannte oder stillgelegte Basisstation.",
            Some("apartment_id"),
        ),
    ];
    for (case, expected, field) in cases {
        let error = create_grant(&store, &signer.client, &person, case, now())
            .await
            .unwrap_err();
        assert_eq!(message(error), (expected, field));
    }
    run(&store, "UPDATE apartments SET state = 'retired'", &[]).await;
    let error = create_grant(&store, &signer.client, &person, wish(1.0), now())
        .await
        .unwrap_err();
    assert_eq!(message(error).1, Some("apartment_id"));
    nothing_written(&store).await;
    assert!(!db.dir.join("signer-audit.jsonl").exists());
    db.close().await;
}

#[tokio::test]
async fn every_action_needs_the_permission_and_a_token_a_fresh_second_factor() {
    let (db, store) = database().await;
    let signer = signer(&db, 4, 4).await;
    let grant = create_grant(&store, &signer.client, &actor(1), wish(1.0), now())
        .await
        .unwrap();
    let mut outsider = actor(1);
    outsider.permissions = vec!["users.manage".to_owned(), "maintenance".to_owned()];
    let missing = |e: RuleError| assert!(matches!(e, RuleError::MissingPermission), "{e:?}");
    missing(
        create_grant(&store, &signer.client, &outsider, wish(1.0), now())
            .await
            .unwrap_err(),
    );
    missing(
        rules::revoke_grant(&store, &outsider, &grant.grant_id, now())
            .await
            .unwrap_err(),
    );
    missing(
        rules::create_token(&store, &outsider, now(), 30)
            .await
            .unwrap_err(),
    );
    missing(
        rules::revoke_token(&store, &outsider, 1, now())
            .await
            .unwrap_err(),
    );
    let form = GrantForm {
        apartment_id: A,
        reason: "x",
        hours: "1",
        kind: "maintenance",
    };
    let refusal = issue_from_form(&store, Some(&signer.client), &outsider, form, now())
        .await
        .unwrap_err();
    assert_eq!(
        (refusal.status, refusal.message.as_str()),
        (403, "Missing permission.")
    );

    let mut stale = actor(1);
    stale.second_factor_confirmed = false;
    let error = rules::create_token(&store, &stale, now(), 30)
        .await
        .unwrap_err();
    assert!(
        matches!(error, RuleError::SecondFactorRequired),
        "{error:?}"
    );
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM maintenance_mcp_tokens").await,
        0
    );
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM maintenance_grants").await,
        1
    );
    assert_eq!(
        count(
            &store,
            "SELECT COUNT(*) FROM maintenance_grants WHERE revoked_at IS NULL"
        )
        .await,
        1
    );
    db.close().await;
}

#[tokio::test]
async fn a_grant_carries_exactly_its_classes_and_ends_on_time() {
    let (db, store) = database().await;
    let signer = signer(&db, 4, 4).await;
    let start = Micros(now().0 / Micros::SECOND * Micros::SECOND);
    let person = actor(7);
    let shell = GrantWish {
        shell: true,
        ..wish(1.0)
    };
    let plain = create_grant(
        &store,
        &signer.client,
        &person,
        wish(24.0),
        Micros(start.0 + 5),
    )
    .await
    .unwrap();
    assert_eq!(plain.classes, [ToolClass::See, ToolClass::Check]);
    assert_eq!(plain.expires_at, Micros(start.0 + 86_400 * Micros::SECOND));
    let signed = plain.signed.grant().unwrap();
    assert_eq!(
        (signed.apartment_id.as_str(), signed.person.as_str()),
        (A, "person7")
    );
    assert!(fleet_server::crypto::verify_signature(
        &signer.key.verifying_key().to_bytes(),
        &fleet_protocol::maintenance::decode_signature(&plain.signed.signature).unwrap(),
        &fleet_protocol::maintenance::grant_signing_message(&plain.signed.payload),
    ));

    let has = async |apartment: &str, user: i64, at: Micros, class: ToolClass| {
        active_grant(&store, apartment, user, at, class)
            .await
            .unwrap()
            .is_some()
    };
    assert!(has(A, 7, start, ToolClass::See).await);
    assert!(!has(A, 7, start, ToolClass::Shell).await);
    assert!(!has(A, 7, start, ToolClass::Fix).await);
    assert!(!has(B, 7, start, ToolClass::See).await, "another flat");
    assert!(!has(A, 8, start, ToolClass::See).await, "another person");
    assert!(has(A, 7, Micros(plain.expires_at.0 - 1), ToolClass::See).await);
    assert!(
        !has(A, 7, plain.expires_at, ToolClass::See).await,
        "expired"
    );
    assert!(
        !has(A, 7, Micros(plain.expires_at.0 + 1), ToolClass::See).await,
        "expired a moment ago"
    );

    let other = create_grant(&store, &signer.client, &actor(8), shell, start)
        .await
        .unwrap();
    assert_eq!(other.classes, [ToolClass::Shell]);
    assert!(has(A, 8, start, ToolClass::Shell).await);
    assert!(!has(A, 8, start, ToolClass::See).await);
    assert_eq!(
        count(
            &store,
            "SELECT COUNT(*) FROM maintenance_audit WHERE status = 'created'"
        )
        .await,
        2
    );
    db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_revocation_counts_once_and_is_queued_for_the_gateway() {
    let (db, store) = database().await;
    let signer = signer(&db, 4, 4).await;
    let at = now();
    let grant = create_grant(&store, &signer.client, &actor(1), wish(1.0), at)
        .await
        .unwrap();
    let mut tasks = tokio::task::JoinSet::new();
    for _ in 0..8 {
        let (store, id) = (db.store().await, grant.grant_id.clone());
        tasks.spawn(async move {
            rules::revoke_grant(&store, &actor(2), &id, at)
                .await
                .unwrap()
        });
    }
    let mut wins = 0;
    while let Some(result) = tasks.join_next().await {
        wins += usize::from(result.unwrap());
    }
    assert_eq!(wins, 1);
    assert!(
        list_active_grants(&store, at, None)
            .await
            .unwrap()
            .is_empty()
    );
    let pending = fleet_server::maintenance::device::pending(&store, A, at)
        .await
        .unwrap();
    assert_eq!(pending.len(), 1);
    assert_eq!(
        pending[0].revoke_grant_id.as_deref(),
        Some(grant.grant_id.as_str())
    );
    // Deliverable as long as any grant can live.
    let last = Micros(at.0 + 86_400 * Micros::SECOND - 1);
    assert_eq!(
        fleet_server::maintenance::device::pending(&store, A, last)
            .await
            .unwrap()
            .len(),
        1
    );
    assert!(
        fleet_server::maintenance::device::pending(&store, B, at)
            .await
            .unwrap()
            .is_empty()
    );
    let audit = store.maintenance_audit(Some(A), 10).await.unwrap();
    assert_eq!(
        (audit[0].status.as_str(), audit[0].person.as_str()),
        ("revoked", "person2")
    );
    assert_eq!(audit.len(), 2);
    assert!(
        !rules::revoke_grant(&store, &actor(1), "0".repeat(32).as_str(), at)
            .await
            .unwrap()
    );
    db.close().await;
}

#[tokio::test]
async fn without_a_good_signature_nothing_is_written() {
    let (db, store) = database().await;
    let real = signer(&db, 4, 4).await;
    let grant = create_grant(&store, &real.client, &actor(1), wish(1.0), now())
        .await
        .unwrap();
    for table in ["maintenance_grants", "maintenance_audit"] {
        run(&store, &format!("DELETE FROM {table}"), &[]).await;
    }
    let foreign = serde_json::to_string(&grant.signed).unwrap();
    let unreachable = SignerClient::new("http://127.0.0.1:1", SIGNER_TOKEN);
    let wrong_token = SignerClient::new(&real.url, "another-bearer-of-the-same-length");
    let cases = [
        (unreachable, SignError::Unavailable),
        (wrong_token, SignError::Unavailable),
        (
            fake_signer(StatusCode::OK, "{}".into()).await,
            SignError::Unavailable,
        ),
        (
            fake_signer(StatusCode::OK, "x".repeat(100_000)).await,
            SignError::Unavailable,
        ),
        (
            fake_signer(StatusCode::INTERNAL_SERVER_ERROR, foreign.clone()).await,
            SignError::Unavailable,
        ),
        (
            fake_signer(StatusCode::FOUND, foreign.clone()).await,
            SignError::Unavailable,
        ),
        // A valid signature over some other grant.
        (
            fake_signer(StatusCode::OK, foreign).await,
            SignError::Unavailable,
        ),
        (
            fake_signer(StatusCode::TOO_MANY_REQUESTS, "no".into()).await,
            SignError::Refused,
        ),
    ];
    for (client, expected) in cases {
        let error = create_grant(&store, &client, &actor(1), wish(1.0), now())
            .await
            .unwrap_err();
        match error {
            RuleError::Signer(found) => assert_eq!(found, expected),
            other => panic!("{other:?}"),
        }
    }
    nothing_written(&store).await;
    db.close().await;
}

#[tokio::test]
async fn the_form_answers_like_the_page() {
    let (db, store) = database().await;
    let signer = signer(&db, 1, 1).await;
    let person = actor(1);
    let ask = async |signer: Option<&SignerClient>, kind: &str, hours: &str| {
        let form = GrantForm {
            apartment_id: A,
            reason: "Störung",
            hours,
            kind,
        };
        issue_from_form(&store, signer, &person, form, now()).await
    };
    let refusal = ask(None, "nonsense", "x").await.unwrap_err();
    assert_eq!(refusal.status, 503);
    assert!(
        refusal
            .message
            .starts_with("Der Signierdienst ist nicht eingerichtet.")
    );
    let client = Some(&signer.client);
    let refusal = ask(client, "nonsense", "1").await.unwrap_err();
    assert_eq!(
        (refusal.status, refusal.message.as_str()),
        (400, "Unbekannte Art der Freigabe.")
    );
    let refusal = ask(client, "maintenance", "eins").await.unwrap_err();
    assert_eq!((refusal.status, refusal.field), (400, Some("hours")));

    // Empty means the kind's own default.
    for (kind, hours) in [("maintenance", 8), ("shell", 1), ("probe", 1)] {
        let before = now().0;
        let grant = ask(client, kind, "  ").await.unwrap();
        let lasts = (grant.expires_at.0 - before + Micros::SECOND) / Micros::SECOND;
        assert!(
            (hours * 3600..=hours * 3600 + 1).contains(&lasts),
            "{kind} {lasts}"
        );
    }
    let comma = ask(client, "maintenance", "0,5").await.unwrap();
    assert_eq!(comma.signed.grant().unwrap().classes.len(), 2);

    let refusal = ask(client, "shell", "1").await.unwrap_err();
    assert_eq!(refusal.status, 429);
    assert!(
        refusal
            .message
            .contains("Freigaben für „Befehle ausführen“")
    );
    let refusal = ask(client, "probe", "1").await.unwrap_err();
    assert!(refusal.message.contains("Stellproben-Freigaben"));
    let dead = SignerClient::new("http://127.0.0.1:1", SIGNER_TOKEN);
    let refusal = ask(Some(&dead), "maintenance", "1").await.unwrap_err();
    assert_eq!(
        (refusal.status, refusal.message.as_str()),
        (
            503,
            "Der Signierdienst ist nicht erreichbar. Keine Freigabe erteilt."
        )
    );
    db.close().await;
}

#[tokio::test]
async fn a_token_is_personal_expires_and_can_be_taken_back() {
    let (db, store) = database().await;
    let at = now();
    for days in [0, 91, -1] {
        let error = rules::create_token(&store, &actor(1), at, days)
            .await
            .unwrap_err();
        assert_eq!(message(error), ("Laufzeit 1 bis 90 Tage.", None));
    }
    let (raw, info) = rules::create_token(&store, &actor(1), at, 90)
        .await
        .unwrap();
    assert!(raw.starts_with("fmcp_") && raw.len() == 48, "{}", raw.len());
    assert_eq!(info.expires_at, Micros(at.0 + 90 * 86_400 * Micros::SECOND));
    let user =
        async |token: &str, at: Micros| rules::user_for_token(&store, token, at).await.unwrap();
    assert_eq!(user(&raw, at).await, Some(1));
    assert_eq!(user(&raw, Micros(info.expires_at.0 - 1)).await, Some(1));
    assert_eq!(user(&raw, info.expires_at).await, None);
    assert_eq!(user(raw.trim_start_matches("fmcp_"), at).await, None);
    assert_eq!(user("fmcp_unknown", at).await, None);
    assert_eq!(
        store.maintenance_tokens(1, at).await.unwrap(),
        std::slice::from_ref(&info)
    );
    assert!(store.maintenance_tokens(2, at).await.unwrap().is_empty());

    assert!(
        !rules::revoke_token(&store, &actor(2), info.id, at)
            .await
            .unwrap()
    );
    assert_eq!(user(&raw, at).await, Some(1));
    assert!(
        rules::revoke_token(&store, &actor(1), info.id, at)
            .await
            .unwrap()
    );
    assert!(
        !rules::revoke_token(&store, &actor(1), info.id, at)
            .await
            .unwrap()
    );
    assert_eq!(user(&raw, at).await, None);
    assert!(store.maintenance_tokens(1, at).await.unwrap().is_empty());
    db.close().await;
}

#[tokio::test]
async fn no_grant_is_stored_for_an_apartment_retired_meanwhile() {
    let (db, store) = database().await;
    run(&store, "UPDATE apartments SET state = 'retired'", &[]).await;
    let _ = store
        .insert_maintenance_grant(NewGrant {
            grant_id: "g",
            apartment_id: A,
            user_id: 1,
            username: "u",
            reason: "r",
            classes: "see",
            created_at: now(),
            expires_at: Micros(now().0 + 60_000_000),
            payload: "p",
            signature: "s",
        })
        .await;
    let stored = "SELECT COUNT(*) FROM maintenance_grants";
    assert_eq!(count(&store, stored).await, 0);
    db.close().await;
}
