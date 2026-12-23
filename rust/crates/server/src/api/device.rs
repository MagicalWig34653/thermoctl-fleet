//! Reports from a registered device.

use axum::extract::{Path, Request, State};
use axum::http::StatusCode;
use fleet_protocol::heartbeat::MAX_CATCH_UP_HEARTBEATS;
use fleet_protocol::zigbee_topology::ZigbeeTopology;
use fleet_protocol::{
    CommandResult, DesiredStateOutcomeReport, Event, Heartbeat, LogExcerpt, RestoreResult,
};

use super::{
    ApiError, ApiResult, AppState, JsonBody, apartment_by_address, apartment_by_token, empty,
};
use crate::store::{CommandResultOutcome, ExcerptOutcome};
use crate::time::{Micros, naive_utc};

const MAX_LOG_EXCERPT_TOTAL_BYTES: usize = 262_144;
const FUTURE_SNAPSHOT_US: i64 = 5 * 60 * Micros::SECOND;

/// Body first, then the apartment the token names.
async fn read(state: &AppState, request: Request) -> Result<(JsonBody, String), ApiError> {
    let (parts, body) = request.into_parts();
    let body = JsonBody::read(&parts.headers, body).await?;
    let apartment = apartment_by_token(&state.store, &parts.headers).await?;
    Ok((body, apartment))
}

fn wrong_apartment() -> ApiError {
    ApiError::new(
        StatusCode::FORBIDDEN,
        "Token is not authorized for the reported apartment.",
    )
}

pub async fn zigbee_topology(State(state): State<AppState>, request: Request) -> ApiResult {
    let (body, apartment) = read(&state, request).await?;
    let topology: ZigbeeTopology = body.model()?;
    if naive_utc(&topology.taken_at)
        .is_none_or(|taken| taken.0 > Micros::now().0 + FUTURE_SNAPSHOT_US)
    {
        return Err(ApiError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Zigbee snapshot timestamp is in the future.",
        ));
    }
    state
        .store
        .save_zigbee_topology(&apartment, &topology)
        .await?;
    Ok(empty(StatusCode::NO_CONTENT))
}

pub async fn heartbeat(State(state): State<AppState>, request: Request) -> ApiResult {
    let (body, apartment) = read(&state, request).await?;
    let heartbeat: Heartbeat = body.model()?;
    if heartbeat.apartment != apartment {
        return Err(wrong_apartment());
    }
    state
        .store
        .save_heartbeats(&apartment, std::slice::from_ref(&heartbeat), Micros::now())
        .await?;
    Ok(empty(StatusCode::NO_CONTENT))
}

pub async fn heartbeats(State(state): State<AppState>, request: Request) -> ApiResult {
    let (body, apartment) = read(&state, request).await?;
    let batch: Vec<Heartbeat> = body.model()?;
    if batch.is_empty() || batch.len() > MAX_CATCH_UP_HEARTBEATS {
        return Err(ApiError::invalid(
            "body",
            format!("expected between 1 and {MAX_CATCH_UP_HEARTBEATS} heartbeats"),
        ));
    }
    if batch.iter().any(|h| h.apartment != apartment) {
        return Err(wrong_apartment());
    }
    state
        .store
        .save_heartbeats(&apartment, &batch, Micros::now())
        .await?;
    Ok(empty(StatusCode::NO_CONTENT))
}

pub async fn event(
    State(state): State<AppState>,
    Path(apartment): Path<String>,
    request: Request,
) -> ApiResult {
    let (parts, body) = request.into_parts();
    let body = JsonBody::read(&parts.headers, body).await?;
    apartment_by_address(&state.store, &parts.headers, &apartment).await?;
    let event: Event = body.model()?;
    state
        .store
        .save_event(&apartment, &event, Micros::now())
        .await?;
    Ok(empty(StatusCode::NO_CONTENT))
}

pub async fn command_result(
    State(state): State<AppState>,
    Path(id): Path<String>,
    request: Request,
) -> ApiResult {
    let (body, apartment) = read(&state, request).await?;
    let result: CommandResult = body.model()?;
    if id != result.id {
        return Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            "Path id and result.id must match.",
        ));
    }
    match state
        .store
        .record_command_result(&apartment, &result, Micros::now())
        .await?
    {
        CommandResultOutcome::NotFound => {
            Err(ApiError::new(StatusCode::NOT_FOUND, "Unknown command."))
        }
        CommandResultOutcome::Conflict => Err(ApiError::new(
            StatusCode::CONFLICT,
            "A different result was already stored for this command.",
        )),
        CommandResultOutcome::Stored | CommandResultOutcome::DuplicateIdentical => {
            Ok(empty(StatusCode::NO_CONTENT))
        }
    }
}

pub async fn log_excerpt(
    State(state): State<AppState>,
    Path(id): Path<String>,
    request: Request,
) -> ApiResult {
    let (body, apartment) = read(&state, request).await?;
    let excerpt: LogExcerpt = body.model()?;
    if id != excerpt.command_id {
        return Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            "Path id and excerpt.command_id must match.",
        ));
    }
    if excerpt.lines.iter().map(String::len).sum::<usize>() > MAX_LOG_EXCERPT_TOTAL_BYTES {
        return Err(ApiError::new(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Log excerpt is too large.",
        ));
    }
    match state
        .store
        .store_log_excerpt(&apartment, &excerpt, Micros::now())
        .await?
    {
        ExcerptOutcome::NotFound => Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "Unknown fetch_logs command.",
        )),
        ExcerptOutcome::AlreadyExists => Err(ApiError::new(
            StatusCode::CONFLICT,
            "A log excerpt was already stored for this command.",
        )),
        ExcerptOutcome::Stored => Ok(empty(StatusCode::NO_CONTENT)),
    }
}

pub async fn desired_state_result(State(state): State<AppState>, request: Request) -> ApiResult {
    let (body, apartment) = read(&state, request).await?;
    let report: DesiredStateOutcomeReport = body.model()?;
    state
        .store
        .record_desired_state_outcome(&apartment, &report, Micros::now())
        .await?;
    Ok(empty(StatusCode::NO_CONTENT))
}

/// Logged only; the pending restore is already gone.
pub async fn restore_result(State(state): State<AppState>, request: Request) -> ApiResult {
    let (body, apartment) = read(&state, request).await?;
    let result: RestoreResult = body.model()?;
    if result.success {
        tracing::info!(apartment = ?apartment, "Restore reported successful");
    } else {
        tracing::warn!(apartment = ?apartment, detail = ?result.detail, "Restore reported failed");
    }
    Ok(empty(StatusCode::NO_CONTENT))
}
