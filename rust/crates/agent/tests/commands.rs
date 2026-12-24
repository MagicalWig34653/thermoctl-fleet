//! Ported from `tests/test_agent_commands_channel.py`.

mod common;

use std::ops::ControlFlow;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use common::TempDir;
use common::tls::{Authority, Reply, Seen, Server};
use fleet_agent::commands::{self, ChannelError, ChannelOptions, Item, ReportError};
use fleet_agent::http::{Client, Trust};
use fleet_protocol::CommandResult;

fn command(id: &str) -> String {
    format!(
        r#"{{"id":"{id}","command":"report_now","expires_at":"2026-12-23T10:00:00Z","protocol_version":1}}"#
    )
}

fn sse(body: &str) -> Reply {
    Reply {
        status: 200,
        headers: vec![("Content-Type".into(), "text/event-stream".into())],
        body: body.as_bytes().to_vec(),
    }
}

fn fleet(handler: impl Fn(&Seen) -> Reply + Send + Sync + 'static) -> (Server, Client) {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), handler);
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    (server, client)
}

/// Runs the channel until `wanted` items arrived.
fn receive(
    client: &Client,
    bookmark: &Path,
    wanted: usize,
) -> (Vec<Item>, Vec<bool>, Vec<f64>, Result<(), ChannelError>) {
    let mut items = Vec::new();
    let mut contacts = Vec::new();
    let slept = std::cell::RefCell::new(Vec::new());
    let result = commands::receive_commands(
        client,
        bookmark,
        &ChannelOptions {
            fallback_poll_interval_s: 60.0,
            sleep: &|seconds| slept.borrow_mut().push(seconds),
        },
        &mut |ok| {
            contacts.push(ok);
            Ok(())
        },
        &mut |item| {
            items.push(item);
            Ok(if items.len() < wanted {
                ControlFlow::Continue(())
            } else {
                ControlFlow::Break(())
            })
        },
    );
    (items, contacts, slept.into_inner(), result)
}

fn id_of(item: &Item) -> &str {
    match item {
        Item::Command(command) => &command.id,
        other => panic!("{other:?}"),
    }
}

#[test]
fn the_bookmark_is_written_only_after_the_item_was_handled() {
    let directory = TempDir::new();
    let bookmark = directory.path().join("last-event-id");
    let body = format!(
        ": ping\n\nid: 0a.1\ndata: {}\n\nid: 0a.2\ndata: {}\n\n",
        command("one"),
        command("two")
    );
    let (server, client) = fleet(move |_| sse(&body));
    let (items, contacts, _, result) = receive(&client, &bookmark, 2);
    result.unwrap();
    assert_eq!(items.iter().map(id_of).collect::<Vec<_>>(), ["one", "two"]);
    assert_eq!(contacts, [true]);
    // The second item made the caller stop, so only the first is bookmarked.
    assert_eq!(std::fs::read_to_string(&bookmark).unwrap(), "0a.1");
    let request = &server.seen()[0];
    assert_eq!(request.target, "/v1/commands");
    assert_eq!(request.header("accept"), Some("text/event-stream"));
    assert_eq!(request.header("last-event-id"), None);

    receive(&client, &bookmark, 1).3.unwrap();
    assert_eq!(server.seen()[1].header("last-event-id"), Some("0a.1"));
}

#[test]
fn a_tampered_bookmark_never_reaches_a_header() {
    let directory = TempDir::new();
    let bookmark = directory.path().join("last-event-id");
    let body = format!("data: {}\n\n", command("one"));
    let (server, client) = fleet(move |_| sse(&body));
    for content in ["1.2\r\nX-Evil: 1", "ABC", &"1".repeat(65), "  "] {
        std::fs::write(&bookmark, content).unwrap();
        receive(&client, &bookmark, 1).3.unwrap();
    }
    std::fs::remove_file(&bookmark).unwrap();
    std::os::unix::fs::symlink("/etc/hostname", &bookmark).unwrap();
    receive(&client, &bookmark, 1).3.unwrap();
    assert!(
        server
            .seen()
            .iter()
            .all(|seen| seen.header("last-event-id").is_none())
    );
}

#[test]
fn other_event_kinds_are_dispatched_by_name_and_broken_ones_dropped() {
    let directory = TempDir::new();
    let desired = r#"{"desired_state":{"revision":3,"services":{"thermoctl":{"image":"i","version":"1","digest":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"zigbee2mqtt":{"image":"i","version":"1","digest":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"mosquitto":{"image":"i","version":"1","digest":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"agent":{"image":"i","version":"1","digest":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},"window":{"from_":"10:00","until":"16:00","not_below_outdoor_temp_c":-5.0}},"pilot_mode":false}"#;
    let body = format!(
        "event: desired_state\nid: 1\ndata: {{}}\n\nevent: maintenance\nid: 2\ndata: nonsense\n\n\
         event: desired_state\nid: 3\ndata: {desired}\n\nid: 4\ndata: {}\n\n",
        command("after")
    );
    let (_server, client) = fleet(move |_| sse(&body));
    let bookmark = directory.path().join("last-event-id");
    let (items, ..) = receive(&client, &bookmark, 2);
    assert!(
        matches!(&items[0], Item::DesiredState(event) if event.desired_state.revision == 3),
        "{:?}",
        items[0]
    );
    assert_eq!(id_of(&items[1]), "after");
    assert_eq!(std::fs::read_to_string(&bookmark).unwrap(), "3");
}

#[test]
fn a_broken_stream_falls_back_to_one_poll_and_honours_retry_after() {
    let directory = TempDir::new();
    let (server, client) = fleet(|seen| match seen.target.as_str() {
        "/v1/commands" => Reply::new(500),
        "/v1/commands?wait=0" => {
            Reply::json(200, &format!("[{}]", command("polled"))).header("Retry-After", "90")
        }
        _ => Reply::new(404),
    });
    let bookmark = directory.path().join("last-event-id");
    std::fs::write(&bookmark, "7.1\n").unwrap();
    let (items, contacts, slept, result) = receive(&client, &bookmark, 2);
    result.unwrap();
    assert_eq!(
        items.iter().map(id_of).collect::<Vec<_>>(),
        ["polled", "polled"]
    );
    assert_eq!(contacts, [false, true, false, true]);
    assert_eq!(slept, [90.0]);
    let seen = server.seen();
    assert_eq!(seen[1].header("last-event-id"), Some("7.1"));
    assert_eq!(seen[2].target, "/v1/maintenance/requests");
    assert_eq!(std::fs::read_to_string(&bookmark).unwrap(), "7.1\n");
}

#[test]
fn an_answer_that_is_no_event_stream_counts_as_lost_contact() {
    let directory = TempDir::new();
    let (_server, client) = fleet(|seen| match seen.target.as_str() {
        "/v1/commands" => Reply::json(200, "{}"),
        "/v1/commands?wait=0" => Reply::json(200, &format!("[{}]", command("polled"))),
        _ => Reply::new(404),
    });
    let (_, contacts, ..) = receive(&client, &directory.path().join("b"), 1);
    assert_eq!(contacts, [true, false, true]);
}

#[test]
fn a_refused_token_is_never_retried() {
    let directory = TempDir::new();
    for (status, challenge, reauth) in [
        (403, "", false),
        (401, "Bearer", false),
        (401, "Bearer error=\"reauth_required\"", true),
    ] {
        let calls = Arc::new(AtomicUsize::new(0));
        let count = calls.clone();
        let (_server, client) = fleet(move |_| {
            count.fetch_add(1, Ordering::Relaxed);
            Reply::new(status).header("WWW-Authenticate", challenge)
        });
        let (_, contacts, _, result) = receive(&client, &directory.path().join("b"), 1);
        match result {
            Err(ChannelError::ReauthRequired(_)) => assert!(reauth),
            Err(ChannelError::Auth(_)) => assert!(!reauth),
            other => panic!("{other:?}"),
        }
        assert!(contacts.is_empty());
        assert_eq!(calls.load(Ordering::Relaxed), 1);
    }
}

fn result(id: &str) -> CommandResult {
    CommandResult {
        id: id.into(),
        successful: true,
        duration_s: 0.0,
        error_text: None,
    }
}

fn buffered(path: &Path) -> Vec<String> {
    let found: Vec<CommandResult> =
        serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    found.into_iter().map(|result| result.id).collect()
}

#[test]
fn results_are_buffered_capped_and_flushed_later() {
    let directory = TempDir::new();
    let outbox = directory.path().join("outbox.json");
    let down = Client::new("https://127.0.0.1:1", Trust::System).unwrap();
    for index in 0..203 {
        commands::report_result(&down, &result(&format!("r{index}")), &outbox).unwrap();
    }
    let ids = buffered(&outbox);
    assert_eq!((ids.len(), ids[0].as_str()), (200, "r3"));
    commands::flush_outbox(&down, &outbox).unwrap();
    assert_eq!(buffered(&outbox).len(), 200);

    let (server, client) = fleet(|seen| {
        if seen.target == "/v1/commands/r3/result" {
            Reply::new(409)
        } else {
            Reply::new(204)
        }
    });
    commands::flush_outbox(&client, &outbox).unwrap();
    assert_eq!(server.seen().len(), 200);
    assert!(buffered(&outbox).is_empty());
}

#[test]
fn a_refused_result_is_an_error_and_not_buffered() {
    let directory = TempDir::new();
    let outbox = directory.path().join("outbox.json");
    let (server, client) = fleet(|_| Reply::new(409));
    let refused = commands::report_result(&client, &result("x"), &outbox);
    assert!(
        matches!(refused, Err(ReportError::Refused(_))),
        "{refused:?}"
    );
    assert_eq!(server.seen()[0].target, "/v1/commands/x/result");
    assert!(!outbox.exists());
}
