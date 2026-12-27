//! The agent side of the queue: the poll route, the result route and the
//! events of the command stream. Every read and write is scoped to the
//! apartment the device token names.

use axum::Router;
use axum::extract::{Request, State};
use axum::http::StatusCode;
use axum::routing::{get, post};
use fleet_protocol::maintenance::{
    MaintenanceOutput, MaintenanceRequest, MaintenanceResult, MaintenanceTool, RejectionReason,
};

use super::outputs;
use crate::api::{
    ApiError, ApiResult, AppState, JsonBody, apartment_by_token, empty, json_response,
};
use crate::db::{DbError, Result};
use crate::store::Store;
use crate::time::Micros;

/// The requests waiting for one gateway, marked as delivered.
pub async fn pending(
    store: &Store,
    apartment: &str,
    now: Micros,
) -> Result<Vec<MaintenanceRequest>> {
    store
        .pending_maintenance_requests(apartment, now, |body| {
            let request: MaintenanceRequest = serde_json::from_str(body).ok()?;
            let grant_id = match &request.grant {
                Some(signed) => Some(signed.grant().ok()?.grant_id),
                None => None,
            };
            Some((grant_id, request))
        })
        .await
}

/// `false` for a request that is not this gateway's. Shell output goes to
/// memory for the waiting call; the database gets the result without it. An
/// answer to a request that was answered or given up is accepted and dropped. An
/// output of another kind than the request asked for counts as a failed tool.
pub async fn store_result(
    store: &Store,
    apartment: &str,
    mut result: MaintenanceResult,
    now: Micros,
) -> Result<bool> {
    let ok = result.ok;
    let request_id = result.request_id.clone();
    store
        .store_maintenance_result(apartment, &request_id, ok, now, |tool| {
            let unreadable = |_| DbError::other("maintenance result does not serialize");
            if let Some(output) = &result.output {
                let output = serde_json::to_value(output).map_err(unreadable)?;
                if output["kind"].as_str() != tool.map(MaintenanceTool::as_str) {
                    result = MaintenanceResult {
                        request_id: result.request_id,
                        ok: false,
                        tool,
                        rejection: Some(RejectionReason::ToolFailed),
                        output: None,
                    };
                }
            }
            if let Some(MaintenanceOutput::Shell(shell)) = &mut result.output {
                outputs::keep(&request_id, std::mem::take(&mut shell.output), now);
            }
            serde_json::to_string(&result).map_err(unreadable)
        })
        .await
}

async fn requests(State(state): State<AppState>, request: Request) -> ApiResult {
    let apartment = apartment_by_token(&state.store, request.headers()).await?;
    let pending = pending(&state.store, &apartment, Micros::now()).await?;
    Ok(json_response(StatusCode::OK, &pending))
}

async fn results(State(state): State<AppState>, request: Request) -> ApiResult {
    let (parts, body) = request.into_parts();
    let body = JsonBody::read(&parts.headers, body).await?;
    let apartment = apartment_by_token(&state.store, &parts.headers).await?;
    let result: MaintenanceResult = body.model()?;
    if !store_result(&state.store, &apartment, result, Micros::now()).await? {
        return Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "Unknown maintenance request.",
        ));
    }
    Ok(empty(StatusCode::NO_CONTENT))
}

pub fn routes() -> Router<AppState> {
    Router::new()
        .route("/v1/maintenance/requests", get(requests))
        .route("/v1/maintenance/results", post(results))
}
