//! Ordinary certificate checking: trusted authority, name, validity; so a
//! renewed certificate with a new key keeps working.

mod common;

use common::tls::{Authority, Reply, Server};
use fleet_agent::http::{Client, HttpError, Request, Trust};

fn client(server: &Server, authority: &Authority) -> Client {
    Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap()
}

fn ok_server(authority: &Authority, name: &str, last_year: i32) -> Server {
    Server::start(authority.leaf(name, last_year), |_| Reply::new(204))
}

fn get(client: &Client) -> Result<u16, HttpError> {
    client.send(Request::get("/healthz")).map(|r| r.status)
}

#[test]
fn a_renewed_certificate_with_a_new_key_keeps_working() {
    let authority = Authority::new();
    let server = ok_server(&authority, "127.0.0.1", 2040);
    let client = client(&server, &authority);
    assert_eq!(get(&client).unwrap(), 204);
    server.renew(authority.leaf("127.0.0.1", 2041));
    assert_eq!(get(&client).unwrap(), 204);
}

fn refused(server: &Server, client: &Client) {
    client.set_bearer(Some("test-token"));
    assert!(matches!(get(client), Err(HttpError::Transport(_))));
    // Not a single request byte reached the server.
    assert!(server.seen().is_empty());
}

#[test]
fn an_expired_certificate_is_refused() {
    let authority = Authority::new();
    let server = ok_server(&authority, "127.0.0.1", 2021);
    refused(&server, &client(&server, &authority));
}

#[test]
fn a_certificate_that_is_not_yet_valid_is_refused() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf_between("127.0.0.1", 2090, 2099), |_| {
        Reply::new(204)
    });
    refused(&server, &client(&server, &authority));
}

#[test]
fn a_certificate_for_another_name_is_refused() {
    let authority = Authority::new();
    let server = ok_server(&authority, "other.example", 2040);
    refused(&server, &client(&server, &authority));
}

#[test]
fn a_foreign_authority_is_refused() {
    let authority = Authority::new();
    let server = ok_server(&authority, "127.0.0.1", 2040);
    refused(&server, &client(&server, &Authority::new()));
    // And by the system's trust store, which production uses.
    refused(&server, &Client::new(&server.url(), Trust::System).unwrap());
}

#[test]
fn only_https_addresses_are_accepted() {
    for address in [
        "http://example.invalid",
        "ftp://example.invalid",
        "x",
        "https://",
    ] {
        assert!(Client::new(address, Trust::System).is_err(), "{address}");
    }
}

#[test]
fn redirects_are_not_followed_and_prefixes_are_kept() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2040), |_| {
        Reply::new(302).header("Location", "/elsewhere")
    });
    let client = Client::new(
        &format!("{}/fleet/", server.url()),
        Trust::Only(authority.pem.clone()),
    )
    .unwrap();
    client.set_bearer(Some("test-token"));
    let response = client.send(Request::get("/v1/commands?wait=0")).unwrap();
    assert_eq!(response.status, 302);
    let seen = server.seen();
    assert_eq!(seen.len(), 1);
    assert_eq!(seen[0].target, "/fleet/v1/commands?wait=0");
    assert_eq!(seen[0].header("authorization"), Some("Bearer test-token"));
}

#[test]
fn nothing_in_the_sources_can_switch_checking_off() {
    let source = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
    for entry in std::fs::read_dir(source).unwrap() {
        let text = std::fs::read_to_string(entry.unwrap().path()).unwrap();
        for word in ["danger", "accept_invalid", "ServerCertVerifier"] {
            assert!(!text.contains(word), "{word}");
        }
    }
}
