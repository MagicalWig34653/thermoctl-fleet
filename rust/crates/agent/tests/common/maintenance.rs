//! A signed maintenance request and the thermoctl the control probe talks to.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::mpsc;
use std::thread;

use ed25519_dalek::{Signer, SigningKey};
use fleet_protocol::maintenance::{MaintenanceRequest, encode_signature, grant_signing_message};
use serde_json::{Value, json};

/// thermoctl on this device speaks plain HTTP. Hands over each request.
pub fn plain_http(
    answer: impl Fn(&str) -> &'static str + Send + 'static,
) -> (String, mpsc::Receiver<String>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let (sender, receiver) = mpsc::channel();
    thread::spawn(move || {
        for connection in listener.incoming() {
            let mut reader = BufReader::new(connection.unwrap());
            let mut request = String::new();
            let mut length = 0;
            loop {
                let mut line = String::new();
                if reader.read_line(&mut line).unwrap() == 0 {
                    break;
                }
                if let Some((name, value)) = line.split_once(':')
                    && name.eq_ignore_ascii_case("content-length")
                {
                    length = value.trim().parse().unwrap();
                }
                request.push_str(&line);
                if line == "\r\n" {
                    break;
                }
            }
            let mut body = vec![0; length];
            reader.read_exact(&mut body).unwrap();
            request.push_str(std::str::from_utf8(&body).unwrap());
            let reply = answer(&request);
            sender.send(request).unwrap();
            write!(
                reader.get_mut(),
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                 Content-Length: {}\r\nConnection: close\r\n\r\n{reply}",
                reply.len()
            )
            .unwrap();
        }
    });
    (url, receiver)
}

/// `window` is the grant's `not_before` and `expires_at`.
pub fn signed_request(
    key: &SigningKey,
    tool: &str,
    class: &str,
    window: [&str; 2],
    expires_at: &str,
    extra: Value,
) -> MaintenanceRequest {
    let payload = json!({
        "grant_id": "a".repeat(32), "apartment_id": "flat-1", "classes": [class],
        "person": "technician", "reason": "test",
        "not_before": window[0], "expires_at": window[1],
    })
    .to_string();
    let signature = key.sign(&grant_signing_message(&payload));
    let mut request = json!({
        "request_id": uuid(tool), "expires_at": expires_at, "tool": tool,
        "grant": {"payload": payload, "signature": encode_signature(&signature.to_bytes())},
        "revoke_grant_id": null, "lines": null, "command": null, "output": null,
    });
    for (name, value) in extra.as_object().unwrap() {
        request[name] = value.clone();
    }
    serde_json::from_value(request).unwrap()
}

fn uuid(seed: &str) -> String {
    let number: u64 = seed.bytes().map(u64::from).sum::<u64>() + seed.len() as u64 * 1000;
    format!("{number:032x}")
}
