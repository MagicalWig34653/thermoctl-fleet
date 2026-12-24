use std::process::ExitCode;

use fleet_server::server::{Context, Job, serve};
use fleet_server::settings::{Env, SettingsError};
use fleet_server::time::Micros;

const USAGE: &str = "usage: fleet-server [--host ADDRESS] [--port PORT]
       fleet-server run-once JOB [--now 'YYYY-MM-DD HH:MM:SS']";

enum Command {
    Serve { host: String, port: u16 },
    RunOnce { job: Job, now: Option<Micros> },
}

fn parse(mut args: impl Iterator<Item = String>) -> Option<Command> {
    let mut args = args.by_ref().peekable();
    if args.next_if(|a| a == "run-once").is_some() {
        let name = args.next()?;
        let job = Job::ALL.into_iter().find(|j| j.name() == name)?;
        let now = match args.next() {
            None => None,
            Some(flag) if flag == "--now" => Some(Micros::from_sql_text(&args.next()?)?),
            Some(_) => return None,
        };
        return args
            .next()
            .is_none()
            .then_some(Command::RunOnce { job, now });
    }
    let (mut host, mut port) = ("127.0.0.1".to_owned(), 8000);
    while let Some(flag) = args.next() {
        match flag.as_str() {
            "--host" => host = args.next()?,
            "--port" => port = args.next()?.parse().ok()?,
            _ => return None,
        }
    }
    Some(Command::Serve { host, port })
}

async fn stop_signal() {
    use tokio::signal::unix::{SignalKind, signal};
    match signal(SignalKind::terminate()) {
        Ok(mut terminate) => tokio::select! {
            _ = terminate.recv() => {}
            _ = tokio::signal::ctrl_c() => {}
        },
        Err(_) => {
            let _ = tokio::signal::ctrl_c().await;
        }
    }
}

async fn run(command: Command) -> Result<(), SettingsError> {
    let context = Context::connect(Env::from_process()).await?;
    match command {
        Command::RunOnce { job, now } => {
            context.run_job(job, now.unwrap_or_else(Micros::now)).await
        }
        Command::Serve { host, port } => {
            let listener = tokio::net::TcpListener::bind((host.as_str(), port))
                .await
                .map_err(|e| SettingsError(format!("cannot listen: {}", e.kind())))?;
            let address = listener
                .local_addr()
                .map_err(|e| SettingsError(format!("cannot listen: {}", e.kind())))?;
            tracing::info!(%address, "Listening");
            serve(context, listener, stop_signal()).await
        }
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_ansi(false)
        .init();
    let Some(command) = parse(std::env::args().skip(1)) else {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    };
    match run(command).await {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            tracing::error!(%error, "fleet-server failed");
            ExitCode::FAILURE
        }
    }
}
