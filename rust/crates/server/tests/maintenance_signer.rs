//! The signing service: its own checks, its log and its key file.

mod common;
mod maintenance_support;

use std::os::unix::fs::PermissionsExt;

use common::TestDb;
use fleet_protocol::DateTime;
use fleet_protocol::maintenance::{MaintenanceGrant, SignedGrant, ToolClass};
use fleet_server::maintenance::signer::{generate_private_key, load_private_key, public_key_text};
use fleet_server::time::Micros;
use maintenance_support::*;

fn grant(classes: &[ToolClass], from_now_s: i64, lasts_s: i64) -> MaintenanceGrant {
    let start = Micros(Micros::now().0 + from_now_s * Micros::SECOND);
    let time = |t: Micros| -> DateTime { t.wire().unwrap() };
    MaintenanceGrant {
        grant_id: "0123456789abcdef0123456789abcdef".into(),
        apartment_id: A.into(),
        classes: classes.to_vec(),
        person: "person1".into(),
        reason: "r".into(),
        not_before: time(start),
        expires_at: time(Micros(start.0 + lasts_s * Micros::SECOND)),
    }
}

async fn sign(url: &str, token: Option<&'static str>, body: String) -> (u16, String) {
    http("POST", format!("{url}/v1/sign"), token, Some(body)).await
}

fn json(grant: &MaintenanceGrant) -> String {
    serde_json::to_string(grant).unwrap()
}

#[tokio::test]
async fn refuses_wrong_token_wrong_time_and_long_grants() {
    let db = TestDb::new().await;
    let signer = signer(&db, 4, 4).await;
    let good = grant(&[ToolClass::See], 0, 3600);
    let (status, body) = sign(&signer.url, Some(SIGNER_TOKEN), json(&good)).await;
    assert_eq!(status, 200, "{body}");
    let signed: SignedGrant = serde_json::from_str(&body).unwrap();
    assert_eq!(signed.payload, json(&good));

    for token in [None, Some("another-bearer-of-the-same-length"), Some("")] {
        let (status, body) = sign(&signer.url, token, json(&good)).await;
        assert_eq!(
            (status, body.as_str()),
            (401, r#"{"detail":"Not authorized."}"#)
        );
    }
    for start in [-301, 302] {
        let (status, body) = sign(
            &signer.url,
            Some(SIGNER_TOKEN),
            json(&grant(&[ToolClass::See], start, 3600)),
        )
        .await;
        assert_eq!(
            (status, body.as_str()),
            (422, r#"{"detail":"A grant starts now."}"#),
            "{start}"
        );
    }
    let day = json(&grant(&[ToolClass::See], 0, 24 * 3600));
    assert_eq!(
        sign(&signer.url, Some(SIGNER_TOKEN), day.clone()).await.0,
        200
    );
    // Longer than allowed cannot be built in Rust, so the text is changed.
    let start = Micros::now();
    let at = |s: i64| {
        Micros(start.0 + s * Micros::SECOND)
            .wire()
            .unwrap()
            .to_string()
    };
    for (classes, seconds) in [
        (r#"["see"]"#, 24 * 3600 + 1),
        (r#"["shell"]"#, 3601),
        (r#"["fix"]"#, 3601),
        (r#"["shell","see"]"#, 60),
        (r#"[]"#, 60),
        (r#"["root"]"#, 60),
    ] {
        let body = format!(
            r#"{{"grant_id":"{}","apartment_id":"{A}","classes":{classes},"person":"p","reason":"r","not_before":"{}","expires_at":"{}"}}"#,
            "a".repeat(32),
            at(0),
            at(seconds)
        );
        assert_eq!(
            sign(&signer.url, Some(SIGNER_TOKEN), body).await.0,
            422,
            "{classes} {seconds}"
        );
    }
    let (status, body) = http("GET", format!("{}/v1/public-key", signer.url), None, None).await;
    assert_eq!(status, 200);
    assert_eq!(
        body,
        format!(r#"{{"public_key":"{}"}}"#, public_key_text(&signer.key))
    );
    let log = std::fs::read_to_string(db.dir.join("signer-audit.jsonl")).unwrap();
    assert_eq!(log.lines().count(), 2, "only what was signed");
    db.close().await;
}

#[tokio::test]
async fn keeps_an_hourly_budget_and_refuses_when_its_log_is_unreadable() {
    let db = TestDb::new().await;
    let signer = signer(&db, 2, 1).await;
    let shell = json(&grant(&[ToolClass::Shell], 0, 60));
    let fix = json(&grant(&[ToolClass::See, ToolClass::Fix], 0, 60));
    let see = json(&grant(&[ToolClass::See], 0, 60));
    let ask = async |body: &str| sign(&signer.url, Some(SIGNER_TOKEN), body.to_owned()).await;
    assert_eq!(ask(&shell).await.0, 200);
    assert_eq!(ask(&shell).await.0, 200);
    let (status, body) = ask(&shell).await;
    assert_eq!(
        (status, body.as_str()),
        (
            429,
            r#"{"detail":"shell grant budget for this hour used up."}"#
        )
    );
    assert_eq!(ask(&fix).await.0, 200);
    assert_eq!(
        ask(&fix).await.1,
        r#"{"detail":"fix grant budget for this hour used up."}"#
    );
    assert_eq!(ask(&see).await.0, 200);

    // Entries older than an hour do not count.
    let log = db.dir.join("signer-audit.jsonl");
    let old = Micros(Micros::now().0 - 3601 * Micros::SECOND).isoformat_utc();
    std::fs::write(
        &log,
        format!("{{\"signed_at\": \"{old}\", \"classes\": [\"shell\"]}}\n\n").repeat(3),
    )
    .unwrap();
    assert_eq!(ask(&shell).await.0, 200);

    for broken in [
        "not json\n",
        "{\"classes\": []}\n",
        "{\"signed_at\": \"2026-01-01T00:00:00\", \"classes\": []}\n",
    ] {
        std::fs::write(&log, broken).unwrap();
        let (status, body) = ask(&shell).await;
        assert_eq!(
            (status, body.as_str()),
            (503, r#"{"detail":"Signer audit log unreadable."}"#),
            "{broken}"
        );
        // Grants without a budget do not read the log.
        assert_eq!(ask(&see).await.0, 200);
    }
    db.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parallel_requests_cannot_overrun_the_budget() {
    let db = TestDb::new().await;
    let signer = signer(&db, 3, 1).await;
    let body = json(&grant(&[ToolClass::Shell], 0, 60));
    let mut tasks = tokio::task::JoinSet::new();
    for _ in 0..12 {
        let (url, body) = (signer.url.clone(), body.clone());
        tasks.spawn(async move { sign(&url, Some(SIGNER_TOKEN), body).await.0 });
    }
    let mut signed = 0;
    while let Some(status) = tasks.join_next().await {
        signed += usize::from(status.unwrap() == 200);
    }
    assert_eq!(signed, 3);
    db.close().await;
}

#[tokio::test]
async fn the_key_file_is_private_and_never_overwritten() {
    let db = TestDb::new().await;
    let path = db.dir.join("signer.pem");
    let public = generate_private_key(&path).unwrap();
    assert_eq!(
        std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    assert_eq!(public_key_text(&load_private_key(&path).unwrap()), public);
    assert!(generate_private_key(&path).is_err());
    assert_eq!(public_key_text(&load_private_key(&path).unwrap()), public);
    std::fs::write(
        &path,
        "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n",
    )
    .unwrap();
    assert!(
        load_private_key(&path)
            .unwrap_err()
            .ends_with("is not an Ed25519 private key.")
    );
    db.close().await;
}

/// The server never holds a private key: only the signer module names one.
#[test]
fn only_the_signer_module_touches_a_private_key() {
    fn visit(directory: &std::path::Path, found: &mut Vec<String>) {
        for entry in std::fs::read_dir(directory).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                visit(&path, found);
                continue;
            }
            let text = std::fs::read_to_string(&path).unwrap();
            // Unit tests may sign; the server code may not.
            let text = text.split("#[cfg(test)]").next().unwrap_or_default();
            let names = [
                "SigningKey",
                "load_private_key",
                "SigningService",
                "sign_grant(",
                "PRIVATE KEY",
            ];
            if names.iter().any(|name| text.contains(name)) {
                found.push(path.file_name().unwrap().to_string_lossy().into_owned());
            }
        }
    }
    let mut found = Vec::new();
    visit(
        std::path::Path::new(concat!(env!("CARGO_MANIFEST_DIR"), "/src")),
        &mut found,
    );
    assert_eq!(found, ["signer.rs"]);
}
