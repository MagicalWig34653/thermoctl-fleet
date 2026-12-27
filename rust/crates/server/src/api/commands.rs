//! The downstream connection: `GET /v1/commands`, as SSE or as one poll.

use std::collections::HashSet;
use std::convert::Infallible;
use std::time::Duration;

use axum::body::Body;
use axum::extract::{Query, Request, State};
use axum::http::{HeaderValue, StatusCode, Uri, header};
use axum::response::Response;
use fleet_protocol::{DesiredState, DesiredStateEvent};
use serde::Serialize;
use tokio::sync::{mpsc, watch};
use tokio::time::{Instant, sleep, sleep_until};

use super::{ApiError, ApiResult, AppState, apartment_by_token, bearer, json_response};
use crate::crypto;
use crate::time::Micros;

const POLL_INTERVAL: Duration = Duration::from_secs(1);
const RETRY_MS: u32 = 5_000;

/// The last value of a query parameter.
pub(super) fn query_value(uri: &Uri, name: &str) -> Option<String> {
    let Query(pairs) = Query::<Vec<(String, String)>>::try_from_uri(uri).ok()?;
    pairs
        .into_iter()
        .rev()
        .find(|(key, _)| key == name)
        .map(|(_, value)| value)
}

/// `<epoch>.<sequence>`; anything else resumes from the start.
fn last_event_id(raw: Option<&HeaderValue>, epoch: &str) -> i64 {
    let parsed = raw.and_then(|v| v.to_str().ok()).and_then(|text| {
        let (their_epoch, sequence) = text.split_once('.')?;
        let digits =
            (1..=20).contains(&sequence.len()) && sequence.bytes().all(|b| b.is_ascii_digit());
        // Beyond `i64` no command has the number, which also means "start".
        (their_epoch == epoch && digits).then(|| sequence.parse().unwrap_or(i64::MAX))
    });
    parsed.unwrap_or(0)
}

pub async fn stream(State(state): State<AppState>, request: Request) -> ApiResult {
    let headers = request.headers();
    let apartment = apartment_by_token(&state.store, headers).await?;
    let token_hash = crypto::hash_token(&bearer(headers)?);
    let wait = match query_value(request.uri(), "wait") {
        None => 1,
        Some(text) => text
            .trim()
            .parse::<i64>()
            .map_err(|_| ApiError::invalid("query", "wait: not an integer"))?,
    };
    let epoch = state.store.epoch().await?;
    let after = last_event_id(headers.get("last-event-id"), &epoch);

    if wait == 0 {
        let pending = state
            .store
            .pending_commands(&apartment, after, Micros::now())
            .await?;
        let commands: Vec<_> = pending.into_iter().map(|p| p.command).collect();
        let mut response = json_response(StatusCode::OK, &commands);
        response
            .headers_mut()
            .insert(header::RETRY_AFTER, HeaderValue::from_static("60"));
        return Ok(response);
    }

    let (sender, receiver) = mpsc::channel::<String>(16);
    let events = Events {
        state: state.clone(),
        apartment,
        token_hash,
        epoch,
        sequence: after,
        desired_revision: None,
        sent_maintenance: HashSet::new(),
        sender,
    };
    tokio::spawn(events.run());
    let body = futures_util::stream::unfold(receiver, |mut receiver| async move {
        let message = receiver.recv().await?;
        Some((Ok::<_, Infallible>(message), receiver))
    });
    let mut response = Response::new(Body::from_stream(body));
    let headers = response.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream; charset=utf-8"),
    );
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    headers.insert("x-accel-buffering", HeaderValue::from_static("no"));
    Ok(response)
}

async fn stopped(shutdown: &mut watch::Receiver<bool>) {
    // A dropped sender means the server is gone as well.
    let _ = shutdown.wait_for(|stop| *stop).await;
}

struct Events {
    state: AppState,
    apartment: String,
    token_hash: String,
    epoch: String,
    sequence: i64,
    desired_revision: Option<i64>,
    /// Each request once per connection; the agent knows ids it has seen.
    sent_maintenance: HashSet<String>,
    sender: mpsc::Sender<String>,
}

/// Why a stream ends; the client reconnects.
#[derive(Debug)]
enum End {
    Gone,
    Failed(String),
}

impl From<crate::db::DbError> for End {
    fn from(error: crate::db::DbError) -> Self {
        End::Failed(error.to_string())
    }
}

impl Events {
    async fn emit(&self, event: &str, data: &impl Serialize) -> Result<(), End> {
        let data = serde_json::to_string(data).map_err(|e| End::Failed(e.to_string()))?;
        let message = format!(
            "id: {}.{}\r\nevent: {event}\r\ndata: {data}\r\nretry: {RETRY_MS}\r\n\r\n",
            self.epoch, self.sequence
        );
        self.sender.send(message).await.map_err(|_| End::Gone)
    }

    /// Desired state first: a command may make the agent leave the session.
    async fn poll(&mut self) -> Result<(), End> {
        let store = &self.state.store;
        // Rotated or removed: the stream ends, the agent reconnects and is told why.
        let owner = store.apartment_by_token_hash(&self.token_hash).await?;
        if owner.as_ref() != Some(&self.apartment) {
            return Err(End::Gone);
        }
        if let Some(row) = store.desired_state(&self.apartment).await?
            && self.desired_revision != Some(row.revision)
        {
            let desired_state: DesiredState = serde_json::from_str(&row.state_json)
                .map_err(|_| End::Failed("stored desired state does not validate".into()))?;
            let pilot_mode = store
                .apartment(&self.apartment)
                .await?
                .is_some_and(|a| a.pilot_mode);
            self.emit(
                "desired_state",
                &DesiredStateEvent {
                    desired_state,
                    pilot_mode,
                },
            )
            .await?;
            self.desired_revision = Some(row.revision);
        }
        let maintenance =
            crate::maintenance::device::pending(&self.state.store, &self.apartment, Micros::now())
                .await?;
        for request in maintenance {
            if !self.sent_maintenance.contains(&request.request_id) {
                self.emit("maintenance", &request).await?;
                self.sent_maintenance.insert(request.request_id);
            }
        }
        let pending = self
            .state
            .store
            .pending_commands(&self.apartment, self.sequence, Micros::now())
            .await?;
        for item in pending {
            self.sequence = item.sequence;
            self.emit("message", &item.command).await?;
        }
        Ok(())
    }

    async fn run(mut self) {
        let interval = self.state.config.ping_interval;
        let mut next_ping = Instant::now() + interval;
        let mut shutdown = self.state.shutdown.clone();
        loop {
            match self.poll().await {
                Ok(()) => {}
                Err(End::Gone) => return,
                Err(End::Failed(cause)) => {
                    tracing::error!(cause, "Command stream failed");
                    return;
                }
            }
            let next_poll = sleep(POLL_INTERVAL);
            tokio::pin!(next_poll);
            loop {
                tokio::select! {
                    () = &mut next_poll => break,
                    () = sleep_until(next_ping) => {
                        let now = Micros::now().isoformat_utc().replacen('T', " ", 1);
                        if self.sender.send(format!(": ping - {now}\r\n\r\n")).await.is_err() {
                            return;
                        }
                        next_ping += interval;
                    }
                    () = self.sender.closed() => return,
                    () = stopped(&mut shutdown) => return,
                }
            }
        }
    }
}
