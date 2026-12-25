//! Nothing secret reaches a log, at any level, over a whole run.

mod common;
mod maintenance_support;

use std::io::Write;
use std::sync::{Arc, Mutex};

use fleet_server::maintenance::client::SignerClient;
use fleet_server::maintenance::mcp::{Mcp, McpAccount, authorize};
use fleet_server::maintenance::rules::{self, GrantWish, create_grant};
use maintenance_support::*;
use serde_json::{Value, json};

#[derive(Clone, Default)]
struct Captured(Arc<Mutex<Vec<u8>>>);

impl Write for Captured {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[tokio::test]
async fn no_secret_is_logged() {
    let captured = Captured::default();
    let writer = captured.clone();
    tracing_subscriber::fmt()
        .with_max_level(tracing::Level::TRACE)
        .with_writer(move || writer.clone())
        .init();
    let (db, store) = database().await;
    let signer = signer(&db, 4, 4).await;
    let base = fleet(&db).await;
    let wish = GrantWish {
        apartment_id: A,
        reason: "r",
        hours: 1.0,
        shell: true,
        probe: false,
    };
    let grant = create_grant(&store, &signer.client, &actor(1), wish, now())
        .await
        .unwrap();
    let (raw, _) = rules::create_token(&store, &actor(1), now(), 30)
        .await
        .unwrap();
    // The failures log as well.
    let dead = SignerClient::new("http://127.0.0.1:1", SIGNER_TOKEN);
    let wish = GrantWish {
        apartment_id: A,
        reason: "r",
        hours: 1.0,
        shell: false,
        probe: false,
    };
    assert!(
        create_grant(&store, &dead, &actor(1), wish, now())
            .await
            .is_err()
    );

    let mcp = Mcp::new(db.store().await, Some(10.0), Some(10.0));
    let person = authorize(
        Some(McpAccount {
            actor: actor(1),
            locked_until: None,
        }),
        now(),
    )
    .unwrap();
    let arguments = json!({"gateway": A, "command": "command-marker-41c9"});
    let agent = async {
        loop {
            let (_, body) = http(
                "GET",
                format!("{base}/v1/maintenance/requests"),
                Some(TOKEN_A),
                None,
            )
            .await;
            let pending: Vec<Value> = serde_json::from_str(&body).unwrap();
            if let Some(request) = pending.first() {
                let reply = json!({"request_id": request["request_id"], "ok": true, "tool": "shell",
                    "output": {"kind": "shell", "exit_code": 0, "timed_out": false,
                    "truncated": false, "duration_ms": 1, "output": "output-marker-77aa"}});
                let results = format!("{base}/v1/maintenance/results");
                http(
                    "POST",
                    results.clone(),
                    Some(TOKEN_A),
                    Some(reply.to_string()),
                )
                .await;
                // A rejected body must not be echoed into a log either.
                let bad = reply.to_string().replace("\"ok\":true", "\"ok\":7");
                assert_eq!(http("POST", results, Some(TOKEN_A), Some(bad)).await.0, 422);
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }
    };
    let (result, ()) = tokio::join!(
        mcp.call_tool(&person, "shell", arguments.as_object().unwrap()),
        agent
    );
    assert!(result.unwrap().to_string().contains("output-marker-77aa"));

    let log = String::from_utf8(captured.0.lock().unwrap().clone()).unwrap();
    assert!(
        log.contains("Maintenance signer refused or unreachable"),
        "{log}"
    );
    for secret in [
        raw.as_str(),
        SIGNER_TOKEN,
        TOKEN_A,
        "output-marker-77aa",
        "command-marker-41c9",
        &grant.signed.signature,
    ] {
        assert!(!log.contains(secret), "{secret} is in the log");
    }
    assert!(!format!("{:?}", signer.client).contains(SIGNER_TOKEN));
    let stored = common::count(
        &store,
        "SELECT COUNT(*) FROM maintenance_requests WHERE result_json LIKE '%output-marker%'",
    )
    .await;
    assert_eq!(stored, 0);
    let token = format!(
        "SELECT COUNT(*) FROM maintenance_mcp_tokens WHERE token_hash LIKE '%{}%'",
        &raw[5..]
    );
    assert_eq!(common::count(&store, &token).await, 0);
    db.close().await;
}
