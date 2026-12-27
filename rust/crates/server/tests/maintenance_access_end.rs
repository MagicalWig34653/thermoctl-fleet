//! What the Python server does when access is confirmed or ends (cards
//! E94D908D): a fresh second factor per grant, nothing handed out under a
//! revoked grant, a revocation that reaches the gateway.

mod common;
mod maintenance_support;

use common::{count, run};
use fleet_protocol::maintenance::{MaintenanceRequest, MaintenanceTool};
use fleet_server::auth::permission::{Permission, Permissions};
use fleet_server::maintenance::device::pending;
use fleet_server::maintenance::rules::{
    self, ActiveGrant, GrantForm, GrantWish, RuleError, create_grant, issue_from_form,
};
use fleet_server::store::{AdminOutcome, Store};
use maintenance_support::*;

async fn grant(db: &common::TestDb, store: &Store, user: i64) -> ActiveGrant {
    let signer = signer(db, 4, 4).await;
    let wish = GrantWish {
        apartment_id: A,
        reason: "r",
        hours: 1.0,
        shell: false,
        probe: false,
    };
    create_grant(store, &signer.client, &actor(user), wish, now())
        .await
        .unwrap()
}

/// A tool call waiting under `grant`, as the MCP part queues it.
async fn queue_call(store: &Store, grant: &ActiveGrant, request_id: &str) {
    let expires = now().plus(std::time::Duration::from_secs(120));
    let request = MaintenanceRequest {
        request_id: request_id.to_owned(),
        expires_at: expires.wire().unwrap(),
        tool: Some(MaintenanceTool::SystemStatus),
        grant: Some(grant.signed.clone()),
        lines: None,
        revoke_grant_id: None,
        command: None,
        output: None,
    };
    let body = serde_json::to_string(&request).unwrap();
    store
        .insert_maintenance_request(request_id, A, &body, now(), expires)
        .await
        .unwrap();
}

#[tokio::test]
async fn a_grant_needs_a_fresh_second_factor() {
    let (db, store) = database().await;
    let signer = signer(&db, 4, 4).await;
    let mut stale = actor(1);
    stale.second_factor_confirmed = false;
    let wish = GrantWish {
        apartment_id: A,
        reason: "r",
        hours: 1.0,
        shell: false,
        probe: false,
    };
    let error = create_grant(&store, &signer.client, &stale, wish, now())
        .await
        .unwrap_err();
    assert!(
        matches!(error, RuleError::SecondFactorRequired),
        "{error:?}"
    );
    let form = GrantForm {
        apartment_id: A,
        reason: "r",
        hours: "1",
        kind: "maintenance",
    };
    let refusal = issue_from_form(&store, Some(&signer.client), &stale, form, now())
        .await
        .unwrap_err();
    assert_eq!(
        (refusal.status, refusal.field, refusal.message.as_str()),
        (
            400,
            Some("totp_code"),
            "Der Code stimmt nicht oder wurde schon verwendet. Geben Sie einen neuen ein."
        )
    );
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM maintenance_grants").await,
        0
    );
    assert!(!db.dir.join("signer-audit.jsonl").exists());
    db.close().await;
}

#[tokio::test]
async fn a_call_queued_before_the_revocation_is_not_handed_out() {
    let (db, store) = database().await;
    let grant = grant(&db, &store, 1).await;
    queue_call(&store, &grant, &"a".repeat(32)).await;
    assert_eq!(pending(&store, A, now()).await.unwrap().len(), 1);
    run(
        &store,
        "UPDATE maintenance_requests SET delivered_at = NULL",
        &[],
    )
    .await;
    rules::revoke_grant(&store, &actor(1), &grant.grant_id, now())
        .await
        .unwrap();
    let left = pending(&store, A, now()).await.unwrap();
    assert_eq!(left.len(), 1);
    assert_eq!(left[0].revoke_grant_id.as_deref(), Some(&*grant.grant_id));
    let held_back = "SELECT COUNT(*) FROM maintenance_requests WHERE delivered_at IS NULL";
    assert_eq!(count(&store, held_back).await, 1);
    db.close().await;
}

#[tokio::test]
async fn a_revocation_the_gateway_could_not_store_is_handed_out_again() {
    let (db, store) = database().await;
    let grant = grant(&db, &store, 1).await;
    rules::revoke_grant(&store, &actor(1), &grant.grant_id, now())
        .await
        .unwrap();
    let id = pending(&store, A, now()).await.unwrap()[0]
        .request_id
        .clone();
    let base = fleet(&db).await;
    let results = format!("{base}/v1/maintenance/results");
    let answer = |ok: bool| {
        let rejection = if ok {
            ""
        } else {
            r#","rejection":"not_configured""#
        };
        Some(format!(r#"{{"request_id":"{id}","ok":{ok}{rejection}}}"#))
    };
    assert_eq!(
        http("POST", results.clone(), Some(TOKEN_A), answer(false))
            .await
            .0,
        204
    );
    assert_eq!(pending(&store, A, now()).await.unwrap().len(), 1);
    assert_eq!(
        http("POST", results, Some(TOKEN_A), answer(true)).await.0,
        204
    );
    assert!(pending(&store, A, now()).await.unwrap().is_empty());
    db.close().await;
}

#[tokio::test]
async fn a_revocation_is_written_whole_or_not_at_all() {
    let (db, store) = database().await;
    let grant = grant(&db, &store, 1).await;
    run(
        &store,
        "ALTER TABLE maintenance_audit RENAME TO audit_away",
        &[],
    )
    .await;
    rules::revoke_grant(&store, &actor(1), &grant.grant_id, now())
        .await
        .unwrap_err();
    let revoked = "SELECT COUNT(*) FROM maintenance_grants WHERE revoked_at IS NOT NULL";
    assert_eq!(count(&store, revoked).await, 0);
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM maintenance_requests").await,
        0
    );
    db.close().await;
}

#[tokio::test]
async fn ending_an_accounts_access_removes_its_tokens_and_revokes_its_grants() {
    let (db, store) = database().await;
    let own = grant(&db, &store, 1).await;
    let other = grant(&db, &store, 2).await;
    let (mine, _) = rules::create_token(&store, &actor(1), now(), 30)
        .await
        .unwrap();
    let (theirs, _) = rules::create_token(&store, &actor(2), now(), 30)
        .await
        .unwrap();
    rules::end_access_of_user(&store, 1, now()).await.unwrap();
    assert_eq!(
        rules::user_for_token(&store, &mine, now()).await.unwrap(),
        None
    );
    assert_eq!(
        rules::user_for_token(&store, &theirs, now()).await.unwrap(),
        Some(2)
    );
    let left = rules::list_active_grants(&store, now(), None)
        .await
        .unwrap();
    assert_eq!(left.len(), 1);
    assert_eq!(left[0].grant_id, other.grant_id);
    let told = pending(&store, A, now()).await.unwrap();
    assert_eq!(told[0].revoke_grant_id.as_deref(), Some(&*own.grant_id));
    db.close().await;
}

#[tokio::test]
async fn a_refused_change_of_the_last_manager_keeps_the_access() {
    let (db, store) = database().await;
    let mut managing = Permissions::default();
    managing.insert(Permission::UsersManage);
    managing.insert(Permission::MaintenanceMcp);
    store.create_role("managing", managing).await.unwrap();
    store
        .create_role("plain", Permissions::default())
        .await
        .unwrap();
    let role = |name| format!("(SELECT id FROM ui_roles WHERE name = '{name}')");
    let user = format!(
        "INSERT INTO ui_users (id, username, password_hash, totp_secret, failed_attempts, \
         created_at, role_id) VALUES (1, 'only', 'x', 'x', 0, ?, {})",
        role("managing")
    );
    run(&store, &user, &[now().into()]).await;
    grant(&db, &store, 1).await;
    rules::create_token(&store, &actor(1), now(), 30)
        .await
        .unwrap();
    let id = |name: &'static str| {
        let sql = format!("SELECT id FROM ui_roles WHERE name = '{name}'");
        let store = &store;
        async move { count(store, &sql).await }
    };

    let removed = store.remove_user(1).await.unwrap();
    let demoted = store.change_user_role(1, id("plain").await).await.unwrap();
    let edited = store
        .update_role(id("managing").await, "managing", Permissions::default())
        .await
        .unwrap();

    for outcome in [removed, demoted, edited] {
        assert_eq!(outcome, AdminOutcome::LastManager);
    }
    let tokens = "SELECT COUNT(*) FROM maintenance_mcp_tokens";
    assert_eq!(count(&store, tokens).await, 1);
    let running = "SELECT COUNT(*) FROM maintenance_grants WHERE revoked_at IS NULL";
    assert_eq!(count(&store, running).await, 1);
    db.close().await;
}
