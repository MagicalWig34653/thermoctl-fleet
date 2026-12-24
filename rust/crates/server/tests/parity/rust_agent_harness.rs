//! The Rust agent's own stream client, executor and result upload, with the
//! shell socket pointed at a scripted one. Same command line as
//! `python_agent_harness.py`. Not a target of this crate: copy it into
//! `crates/agent/examples/`, build it there and set
//! `FLEET_RUST_AGENT_HARNESS` to the binary.

use std::io::Write;
use std::ops::ControlFlow;
use std::path::PathBuf;
use std::time::Duration;

use fleet_agent::commands::{ChannelOptions, Item, receive_commands};
use fleet_agent::http::{Client, Trust};
use fleet_agent::maintenance::{Executor, Sources, load_public_key, report_result};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [base, ca, token, apartment, public_key, state, shell_socket, count] = &args[..] else {
        return Err("BASE CA TOKEN APARTMENT PUBLIC_KEY STATE_DIR SHELL_SOCKET COUNT".into());
    };
    let state = PathBuf::from(state);
    let mut sources = Sources::new(state.clone());
    sources.shell_socket = shell_socket.into();
    let mut executor = Executor::new(
        apartment.clone(),
        load_public_key(public_key.as_ref())?,
        state.join("maintenance-state.json"),
        state.join("local.log"),
        sources,
    );
    let client = Client::new(base, Trust::Only(std::fs::read(ca)?))?;
    client.set_bearer(Some(token));
    let mut left: u32 = count.parse()?;
    let options = ChannelOptions {
        fallback_poll_interval_s: 1.0,
        sleep: &|seconds| std::thread::sleep(Duration::from_secs_f64(seconds)),
    };
    receive_commands(
        &client,
        &state.join("last-event-id"),
        &options,
        &mut |_| Ok(()),
        &mut |item| {
            let Item::Maintenance(request) = item else {
                return Ok(ControlFlow::Continue(()));
            };
            let result = executor.handle(&request);
            report_result(&client, &result);
            let line = serde_json::to_string(&result).unwrap_or_default();
            let _ = writeln!(std::io::stdout(), "{line}");
            left -= 1;
            Ok(if left == 0 {
                ControlFlow::Break(())
            } else {
                ControlFlow::Continue(())
            })
        },
    )?;
    Ok(())
}
