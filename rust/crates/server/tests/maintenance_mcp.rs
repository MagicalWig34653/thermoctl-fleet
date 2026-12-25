//! The MCP tools against a scripted gateway that answers over the device
//! routes of a real fleet server.

mod common;
mod maintenance_support;

use std::sync::Arc;

use common::{TestDb, count};
use fleet_server::maintenance::Actor;
use fleet_server::maintenance::mcp::{
    Denied, Mcp, McpAccount, McpPerson, Reply, authorize, token_user, tool_schemas,
};
use fleet_server::maintenance::rules::{self, GrantWish, create_grant};
use fleet_server::store::Store;
use fleet_server::time::Micros;
use maintenance_support::*;
use serde_json::{Value, json};

fn account(actor: Actor, locked_until: Option<Micros>) -> Option<McpAccount> {
    Some(McpAccount {
        actor,
        locked_until,
    })
}

fn person(user: i64) -> McpPerson {
    authorize(account(actor(user), None), now()).unwrap()
}

async fn grant(db: &TestDb, store: &Store, user: i64, shell: bool, probe: bool) {
    let signer = signer(db, 100, 100).await;
    let wish = GrantWish {
        apartment_id: A,
        reason: "Störung",
        hours: 1.0,
        shell,
        probe,
    };
    create_grant(store, &signer.client, &actor(user), wish, now())
        .await
        .unwrap();
}

async fn call(mcp: &Mcp, user: i64, name: &str, arguments: Value) -> Value {
    mcp.call_tool(&person(user), name, arguments.as_object().unwrap())
        .await
        .unwrap()
}

fn text(result: &Value) -> &str {
    result["content"][0]["text"].as_str().unwrap()
}

/// Answers the next request of gateway A with `reply` (without `request_id`).
fn gateway(base: String, reply: Value) -> tokio::task::JoinHandle<Value> {
    tokio::spawn(async move {
        loop {
            let (_, body) = http(
                "GET",
                format!("{base}/v1/maintenance/requests"),
                Some(TOKEN_A),
                None,
            )
            .await;
            let pending: Vec<Value> = serde_json::from_str(&body).unwrap();
            if let Some(request) = pending.into_iter().next() {
                let mut reply = reply.clone();
                reply["request_id"] = request["request_id"].clone();
                let (status, body) = http(
                    "POST",
                    format!("{base}/v1/maintenance/results"),
                    Some(TOKEN_A),
                    Some(reply.to_string()),
                )
                .await;
                assert_eq!(status, 204, "{body}");
                return request;
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }
    })
}

async fn audit_line(store: &Store) -> (String, String, Option<String>, Option<i64>) {
    let row = store.maintenance_audit(None, 1).await.unwrap().remove(0);
    (row.tool, row.status, row.command, row.exit_code)
}

fn shell_reply(exit: Value, timed_out: bool, output: &str) -> Value {
    json!({"ok": true, "tool": "shell", "output": {"kind": "shell", "exit_code": exit,
        "timed_out": timed_out, "truncated": false, "duration_ms": 3, "output": output}})
}

#[tokio::test]
async fn account_checks_come_before_the_permission() {
    let at = now();
    let mut outsider = actor(1);
    outsider.permissions.clear();
    let denied = |a: Option<McpAccount>| authorize(a, at).err();
    assert_eq!(denied(None), Some(Denied::Unauthorized));
    assert_eq!(
        denied(account(actor(1), Some(Micros(at.0 + 1)))),
        Some(Denied::Unauthorized)
    );
    let manual = Micros::from_sql_text("9999-01-01 00:00:00").unwrap();
    assert_eq!(
        denied(account(outsider.clone(), Some(manual))),
        Some(Denied::Unauthorized)
    );
    assert_eq!(denied(account(outsider, None)), Some(Denied::Forbidden));
    assert_eq!(
        denied(account(actor(1), Some(at))),
        None,
        "lock has run out"
    );

    let (db, store) = database().await;
    let (raw, _) = rules::create_token(&store, &actor(5), at, 1).await.unwrap();
    let user = async |header: String| {
        token_user(&store, Some(header.as_bytes()), now())
            .await
            .unwrap()
    };
    assert_eq!(user(format!("Bearer {raw}")).await, Some(5));
    assert_eq!(user(format!("bEARER  {raw} ")).await, Some(5));
    assert_eq!(user(raw.clone()).await, None);
    assert_eq!(user(format!("Basic {raw}")).await, None);
    assert_eq!(user("Bearer ".into()).await, None);
    assert_eq!(
        user(format!("Bearer {TOKEN_A}")).await,
        None,
        "a device token"
    );
    assert_eq!(token_user(&store, None, now()).await.unwrap(), None);
    db.close().await;
}

#[tokio::test]
async fn json_rpc_methods_and_their_refusals() {
    let (db, _store) = database().await;
    let mcp = Mcp::new(db.store().await, Some(0.0), Some(0.0));
    let ask = async |body: &str| match mcp.handle(&person(1), body.as_bytes()).await.unwrap() {
        Reply::Json(value) => value,
        Reply::Accepted => Value::Null,
    };
    assert_eq!(ask("{").await["error"]["code"], -32700);
    assert_eq!(ask("[1]").await["error"]["code"], -32600);
    assert_eq!(
        ask(r#"{"jsonrpc":"1.0","id":1}"#).await["error"]["code"],
        -32600
    );
    assert_eq!(
        ask(r#"{"jsonrpc":"2.0","method":"ping"}"#).await,
        Value::Null
    );
    assert_eq!(
        ask(r#"{"jsonrpc":"2.0","id":"a","method":"ping"}"#).await,
        json!({"jsonrpc":"2.0","id":"a","result":{}})
    );
    assert_eq!(
        ask(r#"{"jsonrpc":"2.0","id":1,"method":"ping","params":[1]}"#).await["error"]["code"],
        -32602
    );
    assert_eq!(
        ask(r#"{"jsonrpc":"2.0","id":1,"method":"nope"}"#).await["error"]["code"],
        -32601
    );
    assert_eq!(
        ask(r#"{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":5}}"#).await["error"]
            ["code"],
        -32602
    );
    assert_eq!(ask(r#"{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"services","arguments":"x"}}"#).await["error"]["code"], -32602);
    let init = ask(r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}"#).await;
    assert_eq!(init["result"]["protocolVersion"], "2024-11-05");
    let listed = ask(r#"{"jsonrpc":"2.0","id":1,"method":"tools/list"}"#).await;
    assert_eq!(listed["result"]["tools"], Value::Array(tool_schemas()));
    db.close().await;
}

#[test]
fn the_tool_schemas_are_the_recorded_ones() {
    let recorded: Value =
        serde_json::from_str(include_str!("fixtures/maintenance_tools.json")).unwrap();
    assert_eq!(Value::Array(tool_schemas()), recorded["tools"]);
    assert_eq!(
        fleet_server::maintenance::mcp::INSTRUCTIONS,
        recorded["instructions"].as_str().unwrap()
    );
}

#[tokio::test]
async fn bad_arguments_and_missing_grants_send_nothing() {
    let (db, store) = database().await;
    grant(&db, &store, 1, false, false).await;
    let mcp = Mcp::new(db.store().await, Some(0.0), Some(0.0));
    let refused = async |user: i64, name: &str, arguments: Value| {
        let result = call(&mcp, user, name, arguments).await;
        assert_eq!(result["isError"], true);
        result["structuredContent"]["error"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    assert_eq!(refused(1, "reboot", json!({})).await, "unknown_tool");
    for gateway in [json!(null), json!(""), json!(7), json!("x".repeat(129))] {
        assert_eq!(
            refused(1, "services", json!({"gateway": gateway})).await,
            "bad_arguments"
        );
    }
    for lines in [json!(0), json!(201), json!(5.0), json!("5"), json!(false)] {
        assert_eq!(
            refused(1, "logs", json!({"gateway": A, "lines": lines})).await,
            "bad_arguments",
            "{lines}"
        );
    }
    for command in [
        json!(""),
        json!("a\nb"),
        json!("a\u{202e}"),
        json!("x".repeat(2001)),
        json!(null),
    ] {
        assert_eq!(
            refused(1, "shell", json!({"gateway": A, "command": command})).await,
            "bad_arguments"
        );
    }
    for (output, reason) in [
        (json!(0), "r"),
        (json!(true), "r"),
        (json!(1), " "),
        (json!(1), "a\n"),
    ] {
        let arguments = json!({"gateway": A, "output": output, "reason": reason});
        assert_eq!(
            refused(1, "control_probe", arguments).await,
            "bad_arguments"
        );
    }
    let long = json!({"gateway": A, "output": 1, "reason": "x".repeat(201)});
    assert_eq!(refused(1, "control_probe", long).await, "bad_arguments");
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM maintenance_requests").await,
        0
    );
    assert_eq!(
        count(
            &store,
            "SELECT COUNT(*) FROM maintenance_audit WHERE status = 'no_grant'"
        )
        .await,
        0
    );

    // Another flat, another person, another class.
    assert_eq!(
        refused(1, "services", json!({"gateway": B})).await,
        "no_grant"
    );
    assert_eq!(
        refused(2, "services", json!({"gateway": A})).await,
        "no_grant"
    );
    assert_eq!(
        refused(1, "shell", json!({"gateway": A, "command": "id"})).await,
        "no_grant"
    );
    assert_eq!(
        audit_line(&store).await,
        ("shell".into(), "no_grant".into(), Some("id".into()), None)
    );
    assert_eq!(
        refused(
            1,
            "control_probe",
            json!({"gateway": A, "output": 17, "reason": " kalt "})
        )
        .await,
        "no_grant"
    );
    assert_eq!(
        audit_line(&store).await.2.as_deref(),
        Some("Ausgang 17: kalt")
    );
    assert_eq!(
        count(&store, "SELECT COUNT(*) FROM maintenance_requests").await,
        0
    );
    db.close().await;
}

#[tokio::test]
async fn a_shell_grant_opens_the_shell_and_nothing_else() {
    let (db, store) = database().await;
    grant(&db, &store, 1, true, false).await;
    let mcp = Mcp::new(db.store().await, Some(0.0), Some(10.0));
    let base = fleet(&db).await;
    let denied = call(&mcp, 1, "services", json!({"gateway": A})).await;
    assert_eq!(denied["structuredContent"]["error"], "no_grant");

    let agent = gateway(
        base.clone(),
        shell_reply(json!(2), false, "secret shell output"),
    );
    let result = call(&mcp, 1, "shell", json!({"gateway": A, "command": "uptime"})).await;
    let sent = agent.await.unwrap();
    assert_eq!(
        (sent["command"].as_str(), sent["tool"].as_str()),
        (Some("uptime"), Some("shell"))
    );
    assert_eq!(
        result["structuredContent"]["output"]["output"],
        "secret shell output"
    );
    assert!(text(&result).starts_with(r#"{"gateway": "house7-a03", "tool": "shell", "output": {"kind": "shell", "exit_code": 2, "#), "{}", text(&result));
    assert_eq!(
        audit_line(&store).await,
        ("shell".into(), "ok".into(), Some("uptime".into()), Some(2))
    );
    let stored = "SELECT COUNT(*) FROM maintenance_requests WHERE result_json LIKE '%secret%' OR body LIKE '%secret%'";
    assert_eq!(count(&store, stored).await, 0);
    assert_eq!(
        fleet_server::maintenance::outputs::take(sent["request_id"].as_str().unwrap()),
        None,
        "handed over once"
    );

    let agent = gateway(base.clone(), shell_reply(json!(null), true, ""));
    call(
        &mcp,
        1,
        "shell",
        json!({"gateway": A, "command": "sleep 60"}),
    )
    .await;
    agent.await.unwrap();
    assert_eq!(audit_line(&store).await.1, "command_timeout");

    let agent = gateway(base, json!({"ok": false, "rejection": "revoked"}));
    let result = call(&mcp, 1, "shell", json!({"gateway": A, "command": "id"})).await;
    agent.await.unwrap();
    assert_eq!(text(&result), "Das Gateway hat abgelehnt: revoked.");
    assert_eq!(
        audit_line(&store).await,
        ("shell".into(), "revoked".into(), Some("id".into()), None)
    );
    db.close().await;
}

#[tokio::test]
async fn probe_answers_and_timeouts_are_audited() {
    let (db, store) = database().await;
    grant(&db, &store, 1, false, true).await;
    let base = fleet(&db).await;
    let mcp = Mcp::new(db.store().await, Some(10.0), Some(0.0));
    let agent = gateway(
        base,
        json!({"ok": true, "tool": "control_probe", "output":
        {"kind": "control_probe", "accepted": false, "rejection": "pause", "ends_at": null}}),
    );
    let result = call(
        &mcp,
        1,
        "control_probe",
        json!({"gateway": A, "output": 17, "reason": "kalt"}),
    )
    .await;
    let sent = agent.await.unwrap();
    assert_eq!(
        (sent["output"].as_u64(), sent.get("command")),
        (Some(17), Some(&Value::Null))
    );
    assert_eq!(result["isError"], false);
    assert!(text(&result).starts_with("Die Stellprobe wurde vom Gateway abgelehnt: pause. {"));
    assert_eq!(audit_line(&store).await.1, "probe_pause");

    // No answer: the probe and the shell are withdrawn, other calls stay queued.
    let silent = Mcp::new(db.store().await, Some(0.0), Some(0.0));
    let open = "SELECT COUNT(*) FROM maintenance_requests WHERE result_at IS NULL";
    let result = call(
        &silent,
        1,
        "control_probe",
        json!({"gateway": A, "output": 17, "reason": "kalt"}),
    )
    .await;
    assert_eq!(result["structuredContent"]["error"], "timeout");
    assert_eq!(count(&store, open).await, 0);
    call(&silent, 1, "services", json!({"gateway": A})).await;
    assert_eq!(count(&store, open).await, 1);
    assert_eq!(
        audit_line(&store).await,
        ("services".into(), "timeout".into(), None, None)
    );
    db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_person_has_at_most_four_waiting_calls() {
    let (db, store) = database().await;
    grant(&db, &store, 1, false, false).await;
    let mcp = Arc::new(Mcp::new(db.store().await, Some(3.0), Some(0.0)));
    let mut waiting = tokio::task::JoinSet::new();
    for _ in 0..4 {
        let mcp = mcp.clone();
        waiting.spawn(async move { call(&mcp, 1, "services", json!({"gateway": A})).await });
    }
    while count(&store, "SELECT COUNT(*) FROM maintenance_requests").await < 4 {
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    let fifth = call(&mcp, 1, "list_gateways", json!({})).await;
    assert_eq!(fifth["structuredContent"]["error"], "busy");
    let other = call(&mcp, 2, "list_gateways", json!({})).await;
    assert_eq!(text(&other), "[]");
    // A call that is dropped frees its place as well.
    waiting.shutdown().await;
    let after = call(&mcp, 1, "list_gateways", json!({})).await;
    assert_eq!(after["structuredContent"]["gateways"][0]["gateway"], A);
    assert!(
        after["structuredContent"]["gateways"][0]["expires_at"]
            .as_str()
            .unwrap()
            .ends_with("+00:00")
    );
    db.close().await;
}
