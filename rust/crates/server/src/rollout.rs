//! The rollout worker (`fleet/rollout.py`): one apartment at a time, stop at
//! the first that does not come back healthy.

use fleet_protocol::{DesiredState, ServiceState};

use crate::db::{DbError, Result};
use crate::store::{Rollout, RolloutApartment, StartRefused, Store};
use crate::time::Micros;

/// Display-only image names; the agent's own list is the authority.
pub const DISPLAY_SOURCES: [(&str, &str); 4] = [
    ("thermoctl", "ghcr.io/magicalwig34653/thermoctl"),
    ("agent", "ghcr.io/magicalwig34653/thermoctl-agent"),
    ("zigbee2mqtt", "docker.io/koenkk/zigbee2mqtt"),
    ("mosquitto", "docker.io/library/eclipse-mosquitto"),
];

fn hours_after(start: Micros, hours: f64) -> Micros {
    // The cast saturates.
    Micros(start.0.saturating_add((hours * 3_600_000_000.0) as i64))
}

async fn healthy(store: &Store, apartment: &str, not_before: Micros) -> Result<bool> {
    Ok(store
        .latest_heartbeat(apartment)
        .await?
        .is_some_and(|latest| {
            latest.received_at > not_before
                && latest.heartbeat.thermoctl.reachable
                && latest
                    .heartbeat
                    .control
                    .is_some_and(|c| c.last_decision.is_some())
        }))
}

async fn fail(store: &Store, rollout: &str, apartment: &str, reason: &str) -> Result<()> {
    store
        .stop_rollout_at_apartment(
            rollout,
            apartment,
            "failed",
            reason,
            &format!("Wohnung '{apartment}': {reason}"),
        )
        .await
}

async fn time_out(store: &Store, rollout: &str, apartment: &str) -> Result<()> {
    store
        .stop_rollout_at_apartment(
            rollout,
            apartment,
            "timed_out",
            "Zeitüberschreitung: keine bestätigte Rückmeldung.",
            &format!("Wohnung '{apartment}': Zeitüberschreitung."),
        )
        .await
}

fn python_int(value: Option<i64>) -> String {
    value.map_or_else(|| "None".to_owned(), |v| v.to_string())
}

/// One step for one rollout. Everything is read again each time, so a restart
/// repeats nothing.
pub async fn advance_rollout(store: &Store, id: &str, now: Micros) -> Result<()> {
    let Some(rollout) = store.rollout(id).await?.filter(|r| r.state == "running") else {
        return Ok(());
    };
    let apartments = store.rollout_apartments(id).await?;
    if let Some(current) = apartments.iter().find(|a| a.status == "in_progress")
        && !converge(store, &rollout, current, now).await?
    {
        return Ok(());
    }
    start_next(store, id, now).await
}

/// `true` when the apartment in progress converged.
async fn converge(
    store: &Store,
    rollout: &Rollout,
    current: &RolloutApartment,
    now: Micros,
) -> Result<bool> {
    let apartment = &current.apartment_id;
    let revision = store.desired_state(apartment).await?.map(|s| s.revision);
    if revision != current.revision {
        let reason = format!(
            "Sollzustand wurde außerhalb des Rollouts geändert (aktuelle Revision {}, \
             Rollout erwartete Revision {}).",
            python_int(revision),
            python_int(current.revision)
        );
        fail(store, &rollout.id, apartment, &reason).await?;
        return Ok(false);
    }
    let timed_out = current
        .started_at
        .is_some_and(|started| now > hours_after(started, rollout.timeout_hours));
    let outcome = store
        .latest_desired_state_outcome(apartment)
        .await?
        .filter(|o| Some(o.revision) == current.revision);
    if let Some(outcome) = outcome {
        if !outcome.successful {
            fail(store, &rollout.id, apartment, &outcome.reason).await?;
            return Ok(false);
        }
        if healthy(store, apartment, outcome.reported_at).await? {
            store
                .mark_rollout_apartment_converged(&rollout.id, apartment, now)
                .await?;
            if current.is_pilot {
                let apartments = store.rollout_apartments(&rollout.id).await?;
                let mut pilots = apartments.iter().filter(|a| a.is_pilot).peekable();
                if pilots.peek().is_some() && pilots.all(|p| p.status == "converged") {
                    store.set_rollout_pilot_converged(&rollout.id, now).await?;
                }
            }
            return Ok(true);
        }
    }
    if timed_out {
        time_out(store, &rollout.id, apartment).await?;
    }
    Ok(false)
}

async fn start_next(store: &Store, id: &str, now: Micros) -> Result<()> {
    let Some(mut rollout) = store.rollout(id).await?.filter(|r| r.state == "running") else {
        return Ok(());
    };
    let apartments = store.rollout_apartments(id).await?;
    if apartments.iter().any(|a| a.status == "in_progress") {
        return Ok(());
    }
    let Some(next) = apartments.iter().find(|a| a.status == "queued") else {
        if apartments
            .iter()
            .all(|a| a.status == "converged" || a.status == "skipped")
        {
            store.complete_rollout(id).await?;
        }
        return Ok(());
    };
    if !next.is_pilot {
        if apartments
            .iter()
            .any(|a| a.is_pilot && a.status != "converged")
        {
            return Ok(());
        }
        if rollout.pilot_converged_at.is_none() {
            // Heals a crash between marking the pilot and recording the time.
            store.set_rollout_pilot_converged(id, now).await?;
            let Some(again) = store.rollout(id).await? else {
                return Ok(());
            };
            rollout = again;
        }
        let Some(converged_at) = rollout.pilot_converged_at else {
            return Ok(());
        };
        if now < hours_after(converged_at, rollout.stagger_hours) {
            return Ok(());
        }
    }
    let apartment = &next.apartment_id;
    let Some(current) = store.desired_state(apartment).await? else {
        return fail(
            store,
            id,
            apartment,
            "Kein aktueller Sollzustand mehr vorhanden.",
        )
        .await;
    };
    // The `z2m_external` and window settings belong to the apartment and are
    // carried over.
    let mut state: DesiredState = serde_json::from_str(&current.state_json)
        .map_err(|_| DbError::other("the stored desired state does not validate"))?;
    // A name this server does not know ends the step, as Python's KeyError
    // does: never a new revision that changes nothing.
    let unknown = || DbError::other("the rollout names an unknown service");
    let (service, image) = DISPLAY_SOURCES
        .iter()
        .find(|(service, _)| *service == rollout.service)
        .ok_or_else(unknown)?;
    let target = ServiceState {
        image: (*image).to_owned(),
        version: rollout.version.clone(),
        digest: rollout.digest.clone(),
    };
    match *service {
        "thermoctl" => state.services.thermoctl = target,
        "agent" => state.services.agent = target,
        "zigbee2mqtt" => state.services.zigbee2mqtt = target,
        "mosquitto" => state.services.mosquitto = target,
        _ => return Err(unknown()),
    }
    let reason = format!(
        "Rollout {id} ({} -> {}): {}",
        rollout.service, rollout.version, rollout.reason
    );
    match store
        .start_rollout_apartment(id, apartment, state, &reason, now)
        .await
    {
        // `NotQueued`: a second server on the same database was faster.
        Ok(()) | Err(StartRefused::NotQueued) => Ok(()),
        // For example retired since the rollout was created.
        Err(StartRefused::Refused(why)) => fail(store, id, apartment, &why).await,
        Err(StartRefused::Db(error)) => Err(error),
    }
}

/// One step for every running rollout; one failing does not stop the others.
pub async fn advance_all_rollouts(store: &Store, now: Micros) -> Result<()> {
    for id in store.running_rollout_ids().await? {
        if let Err(error) = advance_rollout(store, &id, now).await {
            tracing::error!(rollout = id, %error, "Rollout advance failed");
        }
    }
    Ok(())
}
