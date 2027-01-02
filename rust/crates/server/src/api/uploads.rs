//! Opaque blobs from a device, and the restore it fetches.

use axum::body::Body;
use axum::extract::{Path, Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use fleet_protocol::{
    AGE_HEADER_MAGIC, AgeRecipientReport, BackupKind, MAX_BACKUP_UPLOAD_BYTES,
    MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES, PendingRestore,
};
use futures_util::StreamExt;
use serde_json::json;
use sha2::{Digest, Sha256};

use super::commands::query_value;
use super::{
    ApiError, ApiResult, AppState, JsonBody, apartment_by_token, declared_length, empty,
    json_response,
};
use crate::blobs::PendingUpload;
use crate::crypto;
use crate::store::BundleOutcome;
use crate::time::Micros;

const AGE_PREFIX_BYTES: usize = 4096;

fn content_hash(value: Option<String>) -> Result<String, ApiError> {
    let value = value.ok_or_else(|| ApiError::invalid("query", "content_hash: Field required"))?;
    Ok(value.to_lowercase())
}

fn check_hash_shape(hash: &str) -> Result<(), ApiError> {
    let shaped = hash.len() == 64 && hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
    if shaped {
        Ok(())
    } else {
        Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            "content_hash must be 64 lowercase hex characters (SHA-256).",
        ))
    }
}

/// An upload written to disk, not yet visible.
struct Received {
    pending: PendingUpload,
    size: u64,
    prefix: Vec<u8>,
}

/// Streams the body to disk, never holding more than one chunk and never
/// writing more than the cap.
async fn receive(
    headers: &HeaderMap,
    body: Body,
    mut pending: PendingUpload,
    max: u64,
    what: &str,
    expected_hash: &str,
) -> Result<Received, ApiError> {
    let exceeded = || {
        ApiError::new(
            StatusCode::PAYLOAD_TOO_LARGE,
            format!("{what} exceeds {max} bytes."),
        )
    };
    let mut stream = body.into_data_stream();
    let (mut size, mut hasher, mut prefix) = (0u64, Sha256::new(), Vec::new());
    // A declared length above the cap is refused before anything is read.
    if declared_length(headers).is_some_and(|length| length > max) {
        return Err(exceeded());
    }
    while let Some(chunk) = stream.next().await {
        let chunk =
            chunk.map_err(|_| ApiError::new(StatusCode::BAD_REQUEST, "Request body failed."))?;
        size = size.saturating_add(chunk.len() as u64);
        if size > max {
            return Err(exceeded());
        }
        hasher.update(&chunk);
        let wanted = AGE_PREFIX_BYTES
            .saturating_sub(prefix.len())
            .min(chunk.len());
        prefix.extend_from_slice(&chunk[..wanted]);
        pending.write(&chunk)?;
    }
    if size == 0 {
        return Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            format!("{what} is empty."),
        ));
    }
    if crypto::hex(&hasher.finalize()) != expected_hash {
        return Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            "content_hash does not match the received body.",
        ));
    }
    Ok(Received {
        pending,
        size,
        prefix,
    })
}

/// The age header line followed by at least one recipient stanza.
fn looks_like_an_age_file(prefix: &[u8]) -> bool {
    prefix
        .strip_prefix(AGE_HEADER_MAGIC)
        .and_then(|rest| rest.strip_prefix(b"\n"))
        .is_some_and(|rest| rest.starts_with(b"-> "))
}

/// Runs to the end even when the client disconnects, so that a file which got
/// its name also gets its row, or is removed again.
async fn detached<T: Send + 'static>(
    work: impl Future<Output = Result<T, ApiError>> + Send + 'static,
) -> Result<T, ApiError> {
    tokio::spawn(work).await.map_err(ApiError::internal)?
}

/// Apartment ids become directory names.
fn directory_name(apartment: &str) -> Result<&str, ApiError> {
    if apartment.is_empty() || apartment.contains(['/', '\\', '\0']) || apartment.starts_with('.') {
        Err(ApiError::internal(
            "apartment id is not usable as a directory",
        ))
    } else {
        Ok(apartment)
    }
}

/// `b'...'`, as Python prints the magic bytes.
fn magic_repr() -> String {
    format!("b'{}'", String::from_utf8_lossy(AGE_HEADER_MAGIC))
}

pub async fn backup(State(state): State<AppState>, request: Request) -> ApiResult {
    let (parts, body) = request.into_parts();
    let apartment = apartment_by_token(&state.store, &parts.headers).await?;
    let kind = match query_value(&parts.uri, "kind").as_deref() {
        Some("operational_data") => BackupKind::OperationalData,
        Some("device_config") => BackupKind::DeviceConfig,
        _ => {
            return Err(ApiError::invalid(
                "query",
                "kind: expected operational_data or device_config",
            ));
        }
    };
    let hash = content_hash(query_value(&parts.uri, "content_hash"))?;
    check_hash_shape(&hash)?;
    let kind_name = match kind {
        BackupKind::OperationalData => "operational_data",
        BackupKind::DeviceConfig => "device_config",
    };
    let directory = format!("{}/{kind_name}", directory_name(&apartment)?);
    let pending = state.backups.begin(&directory, "bin")?;
    let received = receive(
        &parts.headers,
        body,
        pending,
        MAX_BACKUP_UPLOAD_BYTES,
        "Backup upload",
        &hash,
    )
    .await?;
    match kind {
        BackupKind::OperationalData if !looks_like_an_age_file(&received.prefix) => {
            return Err(ApiError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                format!(
                    "operational_data upload is not a valid age file (missing the {} header \
                     and a recipient stanza) -- refusing to store plaintext tenant data \
                     (CLAUDE.md security principle 4).",
                    magic_repr()
                ),
            ));
        }
        BackupKind::DeviceConfig => {
            // Up to 200 MB: read and parsed off the async threads.
            let path = received.pending.temp_path().to_owned();
            let is_json = tokio::task::spawn_blocking(move || {
                std::fs::read(path).map(|content| {
                    serde_json::from_slice::<serde::de::IgnoredAny>(&content).is_ok()
                })
            })
            .await
            .map_err(ApiError::internal)??;
            if !is_json {
                return Err(ApiError::new(
                    StatusCode::UNPROCESSABLE_ENTITY,
                    "device_config upload is not valid JSON.",
                ));
            }
        }
        BackupKind::OperationalData => {}
    }
    let size = received.size;
    let size_column = i64::try_from(size).map_err(ApiError::internal)?;
    let summary = detached(async move {
        let path = received.pending.finalize()?;
        match state
            .store
            .create_backup_record(&apartment, kind, size_column, &hash, &path, Micros::now())
            .await
        {
            Ok(summary) => Ok(summary),
            Err(error) => {
                state.backups.delete(&path)?;
                Err(error.into())
            }
        }
    })
    .await?;
    let received_at = summary
        .created_at
        .wire()
        .ok_or_else(|| ApiError::internal("created_at out of range"))?;
    Ok(json_response(
        StatusCode::CREATED,
        &json!({
            "id": summary.backup_id,
            "kind": kind_name,
            "received_at": received_at,
            "size_bytes": size,
            "content_hash": summary.content_hash,
        }),
    ))
}

pub async fn bundle(
    State(state): State<AppState>,
    Path(command_id): Path<String>,
    request: Request,
) -> ApiResult {
    let (parts, body) = request.into_parts();
    let apartment = apartment_by_token(&state.store, &parts.headers).await?;
    let hash = content_hash(query_value(&parts.uri, "content_hash"))?;
    check_hash_shape(&hash)?;
    let pending = state.bundles.begin(directory_name(&apartment)?, "age")?;
    let received = receive(
        &parts.headers,
        body,
        pending,
        MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES,
        "Diagnostic bundle upload",
        &hash,
    )
    .await?;
    if !looks_like_an_age_file(&received.prefix) {
        return Err(ApiError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            format!(
                "diagnostic_bundle upload is not a valid age file (missing the {} header and \
                 a recipient stanza) -- refusing to store plaintext content (CLAUDE.md \
                 security principle 4).",
                magic_repr()
            ),
        ));
    }
    let size = received.size;
    let size_column = i64::try_from(size).map_err(ApiError::internal)?;
    detached(async move {
        let path = received.pending.finalize()?;
        let outcome = state
            .store
            .store_diagnostic_bundle(
                &apartment,
                &command_id,
                size_column,
                &hash,
                &path,
                Micros::now(),
            )
            .await;
        match outcome {
            Ok(BundleOutcome::Stored {
                bundle_id,
                created_at,
            }) => {
                let received_at = created_at
                    .wire()
                    .ok_or_else(|| ApiError::internal("created_at out of range"))?;
                Ok(json_response(
                    StatusCode::CREATED,
                    &json!({
                        "id": bundle_id,
                        "command_id": command_id,
                        "received_at": received_at,
                        "size_bytes": size,
                        "content_hash": hash,
                    }),
                ))
            }
            Ok(BundleOutcome::NotFound) => {
                state.bundles.delete(&path)?;
                Err(ApiError::new(
                    StatusCode::NOT_FOUND,
                    "Unknown diagnostic_bundle command.",
                ))
            }
            Ok(BundleOutcome::AlreadyExists) => {
                state.bundles.delete(&path)?;
                Err(ApiError::new(
                    StatusCode::CONFLICT,
                    "A diagnostic bundle was already stored for this command.",
                ))
            }
            Err(error) => {
                state.bundles.delete(&path)?;
                Err(error.into())
            }
        }
    })
    .await
}

/// Python's `repr` of a string, for the one message that quotes it.
fn python_repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in text.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if c.is_control() => out.push_str(&format!("\\x{:02x}", u32::from(c))),
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

pub async fn age_recipient(State(state): State<AppState>, request: Request) -> ApiResult {
    let (parts, body) = request.into_parts();
    let body = JsonBody::read(&parts.headers, body).await?;
    let apartment = apartment_by_token(&state.store, &parts.headers).await?;
    let report: AgeRecipientReport = body.model()?;
    let recipient = report.recipient;
    if !crypto::is_age_recipient(&recipient) {
        let detail = if recipient.contains("AGE-SECRET-KEY-") {
            "This looks like an age *private* key, not a recipient -- refusing to store it \
             (CLAUDE.md security principle 3)."
                .to_owned()
        } else {
            format!(
                "{} is not a valid age X25519 recipient.",
                python_repr(&recipient)
            )
        };
        return Err(ApiError::new(StatusCode::BAD_REQUEST, detail));
    }
    let device = state
        .store
        .current_device(&apartment)
        .await?
        .ok_or_else(|| {
            ApiError::new(
                StatusCode::NOT_FOUND,
                "No device is currently assigned to this apartment.",
            )
        })?;
    if !state
        .store
        .set_device_age_recipient(&device, &recipient)
        .await?
    {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "This device already has a different age recipient on file.",
        ));
    }
    Ok(empty(StatusCode::OK))
}

/// The restore bound to the assigned device, once.
pub async fn restore(State(state): State<AppState>, request: Request) -> ApiResult {
    let apartment = apartment_by_token(&state.store, request.headers()).await?;
    let nothing = || Ok(empty(StatusCode::NO_CONTENT));
    let store = &state.store;
    let Some(device) = store.current_device(&apartment).await? else {
        return nothing();
    };
    let Some(pending) = store
        .fetch_and_delete_pending_restore(&apartment, &device, Micros::now())
        .await?
    else {
        return nothing();
    };
    let Some(path) = store
        .backup_storage_path(&apartment, &pending.backup_id)
        .await?
    else {
        store
            .finish_restore(&apartment, Some("backup_gone"), Micros::now())
            .await?;
        return nothing();
    };
    let operational = state.backups.read(&path).await?;
    let mut config = None;
    if let Some(summary) = store.latest_device_config_backup(&apartment).await?
        && let Some(path) = store
            .backup_storage_path(&apartment, &summary.backup_id)
            .await?
    {
        config = Some((
            summary.backup_id,
            STANDARD.encode(state.backups.read(&path).await?),
        ));
    }
    let (config_id, config_data) = config.unzip();
    let mut response = json_response(
        StatusCode::OK,
        &PendingRestore {
            key_block_b64: STANDARD.encode(&pending.key_block),
            operational_backup_id: pending.backup_id,
            operational_data_b64: STANDARD.encode(operational),
            device_config_backup_id: config_id,
            device_config_b64: config_data,
        },
    );
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    Ok(response)
}
