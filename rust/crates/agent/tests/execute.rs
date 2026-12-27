//! Ported from `tests/test_agent_loop_execution.py`, `..._loop.py` and
//! `..._fetch_logs.py`.

mod common;

use std::sync::Arc;

use age::x25519::Identity;
use common::TempDir;
use common::docker::{FakeDocker, frames};
use common::tls::{Authority, Reply, Server};
use fleet_agent::backup::BackupConfig;
use fleet_agent::execute::{self, Context, Outcome};
use fleet_agent::http::{Client, Trust};
use fleet_agent::sync::AgentLock;
use fleet_protocol::Command;
use jiff::Timestamp;
use serde_json::{Value, json};

struct Setup {
    directory: TempDir,
    context: Context,
    ids: Vec<String>,
}

fn setup() -> Setup {
    let directory = TempDir::new();
    let root = directory.path();
    let context = Context {
        watchdog_state_path: root.join("state.env"),
        local_log_path: root.join("agent.log"),
        backup: None,
        client: None,
        docker_socket: root.join("no-docker.sock"),
        agent_lock: Arc::new(AgentLock::default()),
        heartbeat: None,
    };
    Setup {
        directory,
        context,
        ids: Vec::new(),
    }
}

fn command(id: &str, kind: &str) -> Command {
    serde_json::from_value(json!({
        "id": id, "command": kind, "expires_at": "2026-12-23T10:15:00Z", "protocol_version": 1,
    }))
    .unwrap()
}

impl Setup {
    fn path(&self) -> std::path::PathBuf {
        self.directory.path().join("executed_command_ids")
    }

    fn run_at(&mut self, command: &Command, now: &str) -> Outcome {
        let path = self.path();
        let now: Timestamp = now.parse().unwrap();
        execute::execute_command(command, &mut self.ids, &self.context, &path, now).unwrap()
    }

    fn run(&mut self, id: &str, kind: &str) -> (bool, Option<String>) {
        let outcome = self.run_at(&command(id, kind), "2026-12-23T10:00:00Z");
        let result = outcome.result.expect("a result");
        assert_eq!(result.id, id);
        (result.successful, result.error_text)
    }

    fn log(&self) -> String {
        std::fs::read_to_string(&self.context.local_log_path).unwrap()
    }
}

fn text(value: &str) -> Option<String> {
    Some(value.to_owned())
}

#[test]
fn an_id_is_executed_once_also_after_a_restart() {
    let mut setup = setup();
    let (successful, _) = setup.run("a", "report_now");
    assert!(!successful);
    assert_eq!(std::fs::read_to_string(setup.path()).unwrap(), "a\n");
    setup.ids = fleet_agent::state::load_executed_ids(&setup.path()).unwrap();
    let again = setup.run_at(&command("a", "report_now"), "2026-12-23T10:00:00Z");
    assert!(again.result.is_none());
    assert!(
        setup
            .log()
            .contains("command report_now id=a: abgelehnt, bereits ausgeführt.")
    );
}

#[test]
fn an_id_outside_the_charset_is_neither_executed_nor_recorded() {
    let mut setup = setup();
    for id in ["a\nb", "../x", "a b", &"x".repeat(129)] {
        let outcome = setup.run_at(&command(id, "report_now"), "2026-12-23T10:00:00Z");
        assert!(outcome.result.is_none(), "{id:?}");
    }
    assert!(setup.ids.is_empty() && !setup.path().exists());
    assert!(
        setup.log().contains("ungültige id 'a\\\\nb'."),
        "{}",
        setup.log()
    );
}

#[test]
fn an_expired_command_is_reported_once_and_not_executed() {
    let mut setup = setup();
    let at_expiry = setup.run_at(&command("on-time", "report_now"), "2026-12-23T10:15:00Z");
    assert_ne!(
        at_expiry.result.unwrap().error_text,
        text(
            "Der Auftrag kam zu spät an und wurde nicht mehr ausgeführt. Bitte noch einmal versuchen."
        )
    );
    let late = setup.run_at(&command("late", "agent_restart"), "2026-12-23T10:15:01Z");
    assert!(!late.exit_after_report);
    assert_eq!(
        late.result.unwrap().error_text,
        text(
            "Der Auftrag kam zu spät an und wurde nicht mehr ausgeführt. Bitte noch einmal versuchen."
        )
    );
    assert!(
        setup
            .log()
            .contains("(expires_at=2026-12-23T10:15:00+00:00).")
    );
    let again = setup.run_at(&command("late", "agent_restart"), "2026-12-23T10:15:01Z");
    assert!(again.result.is_none());
}

#[test]
fn a_rejected_event_is_reported_once_if_it_has_a_usable_id() {
    let mut setup = setup();
    let path = setup.path();
    let mut reject = |id: Option<&str>| {
        execute::handle_rejected(id, "why\nforged", &mut setup.ids, &setup.context, &path)
            .unwrap()
            .result
    };
    assert!(reject(None).is_none());
    assert!(reject(Some("bad id")).is_none());
    let result = reject(Some("r1")).unwrap();
    assert!(!result.successful);
    assert!(
        result
            .error_text
            .unwrap()
            .starts_with("Die Basisstation hat den Auftrag nicht")
    );
    assert!(reject(Some("r1")).is_none());
    assert_eq!(setup.log().lines().count(), 4);
}

#[test]
fn a_restart_needs_a_settled_watchdog_state_and_the_free_lock() {
    let mut setup = setup();
    let state = setup.context.watchdog_state_path.clone();
    let unknown = "Neustart abgelehnt: Der Stand der Basisstation ist unbekannt, ein Neustart wäre nicht sicher.";
    assert_eq!(setup.run("a", "agent_restart"), (false, text(unknown)));
    std::fs::write(&state, "desired=x\n").unwrap();
    assert_eq!(setup.run("b", "agent_restart"), (false, text(unknown)));
    std::fs::write(&state, "desired=x\nproven=y\n").unwrap();
    assert!(!setup.run("c", "agent_restart").0);
    std::fs::write(&state, "desired=x\nproven=x\n").unwrap();
    let outcome = setup.run_at(&command("d", "agent_restart"), "2026-12-23T10:00:00Z");
    assert!(outcome.exit_after_report);
    assert!(outcome.result.unwrap().successful);
    // Held for the rest of the process.
    let wait = std::time::Duration::from_millis(10);
    assert!(setup.context.agent_lock.lock_within(wait).is_none());
}

#[test]
fn handlers_without_their_configuration_fail_honestly() {
    let mut setup = setup();
    for (id, kind, expected) in [
        ("a", "report_now", "Der Versand der Statusmeldung ist"),
        ("b", "fetch_logs", "Protokoll nicht abgerufen:"),
        ("c", "backup_now", "Sicherung abgelehnt:"),
        (
            "d",
            "diagnostic_bundle",
            "Diagnosepaket abgelehnt: Auf der Basisstation ist keine",
        ),
    ] {
        let (successful, error) = setup.run(id, kind);
        assert!(!successful);
        assert!(error.unwrap().starts_with(expected), "{kind}");
    }
}

fn fleet(handler: impl Fn(&str) -> u16 + Send + Sync + 'static) -> (Server, Arc<Client>) {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), move |seen| {
        let status = handler(&seen.target);
        if status == 201 {
            Reply::json(
                201,
                r#"{"id":"b","kind":"device_config","received_at":"2026-12-23T10:00:00Z","size_bytes":1,"content_hash":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}"#,
            )
        } else {
            Reply::new(status)
        }
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    (server, Arc::new(client))
}

#[test]
fn only_filtered_lines_leave_the_device() {
    let mut setup = setup();
    let docker = FakeDocker::start(|_| Reply {
        status: 200,
        headers: Vec::new(),
        body: frames(&["INFO thermoctl.control: room 21.5 C tenant secret\n"]),
    });
    setup.context.docker_socket = docker.socket();
    let (server, client) = fleet(|_| 204);
    setup.context.client = Some(client);
    let (successful, note) = setup.run("logs", "fetch_logs");
    assert!(successful, "{note:?}");
    assert!(note.unwrap().ends_with("übertragen."));
    assert!(docker.seen()[0].target.ends_with("tail=200"));
    let sent = server.seen().remove(0);
    assert_eq!(sent.target, "/v1/commands/logs/logs");
    let body: Value = serde_json::from_slice(&sent.body).unwrap();
    assert_eq!(body["source"], "thermoctl");
    assert!(!String::from_utf8_lossy(&sent.body).contains("secret"));

    let (_server, client) = fleet(|_| 500);
    setup.context.client = Some(client);
    let failed = setup.run("again", "fetch_logs");
    assert_eq!(
        failed,
        (false, text("Das Protokoll ließ sich nicht hochladen."))
    );
}

#[test]
fn a_backup_command_reports_each_kind() {
    let mut setup = setup();
    let root = setup.directory.path().to_path_buf();
    rusqlite::Connection::open(root.join("db"))
        .unwrap()
        .execute_batch("CREATE TABLE t(v)")
        .unwrap();
    setup.context.backup = Some(BackupConfig {
        apartment_id: "flat-1".into(),
        agent_version: "0".into(),
        staging_dir: root.join("staging"),
        thermoctl_db_path: root.join("db"),
        zigbee2mqtt_dir: root.join("z2m"),
        recipients_file: root.join("recipients"),
        watchdog_state_path: None,
    });
    let (server, client) = fleet(|_| 201);
    setup.context.client = Some(client);
    assert_eq!(
        setup.run("a", "backup_now"),
        (
            false,
            text(
                "Gerätekonfiguration: gesichert. Betriebsdaten: nicht gesichert. Auf der Basisstation fehlen die Schlüssel zum Verschlüsseln."
            )
        )
    );
    let keys = [Identity::generate(), Identity::generate()];
    let lines: String = keys
        .iter()
        .map(|k| format!("{}\n", k.to_public()))
        .collect();
    std::fs::write(root.join("recipients"), lines).unwrap();
    assert_eq!(
        setup.run("b", "backup_now"),
        (
            true,
            text("Gerätekonfiguration: gesichert. Betriebsdaten: gesichert.")
        )
    );
    assert_eq!(server.seen().len(), 3);

    let (_server, client) = fleet(|_| 503);
    setup.context.client = Some(client);
    assert_eq!(
        setup.run("c", "backup_now"),
        (
            false,
            text(
                "Gerätekonfiguration: nicht hochgeladen. Betriebsdaten: nicht hochgeladen. Bitte noch einmal versuchen."
            )
        )
    );
}
