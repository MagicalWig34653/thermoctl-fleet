//! The periodic jobs, one function per run; the loops are in `main`.

use std::collections::{BTreeMap, BTreeSet, HashSet};

use crate::alarms::check_alarms;
use crate::blobs::BlobRoot;
use crate::notify;
use crate::rollout::advance_all_rollouts;
use crate::settings::{Env, SettingsError, retention_periods};
use crate::store::Store;
use crate::time::Micros;

const DAILY_KEPT: usize = 14;
const WEEKLY_KEPT: usize = 8;

/// The newest of each of the last 14 days, plus the newest of each of the last
/// 8 further calendar weeks.
pub fn backups_to_keep(backups: &[(String, Micros)]) -> HashSet<&str> {
    let mut by_date = BTreeMap::new();
    let mut by_week = BTreeMap::new();
    for (id, created_at) in backups {
        let Some(date) = created_at.civil().map(|c| c.date()) else {
            // Never delete what cannot be dated.
            continue;
        };
        let iso = date.iso_week_date();
        for (key, map) in [
            ((date.year(), date.month(), date.day()), &mut by_date),
            ((iso.year(), iso.week(), 0), &mut by_week),
        ] {
            let newest = map.entry(key).or_insert((id.as_str(), *created_at, iso));
            if *created_at > newest.1 {
                *newest = (id.as_str(), *created_at, iso);
            }
        }
    }
    let mut kept = HashSet::new();
    let mut covered = BTreeSet::new();
    for (id, _, iso) in by_date.values().rev().take(DAILY_KEPT) {
        kept.insert(*id);
        covered.insert((iso.year(), iso.week()));
    }
    let further = by_week
        .iter()
        .rev()
        .filter(|((year, week, _), _)| !covered.contains(&(*year, *week)));
    for (_, (id, _, _)) in further.take(WEEKLY_KEPT) {
        kept.insert(*id);
    }
    kept
}

fn delete_blobs(root: &BlobRoot, paths: Vec<String>) {
    for path in paths {
        if root.delete(&path).is_err() {
            tracing::warn!("Removing a deleted upload from disk failed.");
        }
    }
}

fn doomed(backups: &[(String, Micros)]) -> Vec<String> {
    let kept = backups_to_keep(backups);
    backups
        .iter()
        .filter(|(id, _)| !kept.contains(id.as_str()))
        .map(|(id, _)| id.clone())
        .collect()
}

pub async fn alarm_check(store: &Store, env: &Env, now: Micros) -> Result<(), SettingsError> {
    let notifiers = notify::configured(store, env, false).await?;
    Ok(check_alarms(store, now, &notifiers).await?)
}

/// Backups of apartments and of external instances; rows first, then files.
/// As in Python, one of the two failing does not skip the other.
pub async fn backup_retention(store: &Store, root: &BlobRoot) -> Result<(), SettingsError> {
    let apartments = apartment_backup_retention(store, root).await;
    let external = external_backup_retention(store, root).await;
    if let (Err(_), Err(error)) = (&apartments, &external) {
        tracing::error!(%error, "External backup retention failed");
    }
    apartments.and(external)
}

async fn apartment_backup_retention(store: &Store, root: &BlobRoot) -> Result<(), SettingsError> {
    for summaries in store.all_backups_grouped().await?.into_values() {
        let pairs: Vec<_> = summaries
            .into_iter()
            .map(|s| (s.backup_id, s.created_at))
            .collect();
        delete_blobs(root, store.delete_backups(&doomed(&pairs)).await?);
    }
    Ok(())
}

async fn external_backup_retention(store: &Store, root: &BlobRoot) -> Result<(), SettingsError> {
    for pairs in store.all_external_backups_grouped().await?.into_values() {
        delete_blobs(root, store.delete_external_backups(&doomed(&pairs)).await?);
    }
    Ok(())
}

pub async fn data_retention(store: &Store, env: &Env, now: Micros) -> Result<(), SettingsError> {
    let periods = retention_periods(store, env).await?;
    let heartbeats = store
        .delete_heartbeats_older_than(now.minus(periods.heartbeats))
        .await?;
    let events = store
        .delete_events_older_than(now.minus(periods.faults))
        .await?;
    let alarms = store
        .delete_alarms_older_than(now.minus(periods.faults))
        .await?;
    if heartbeats + events + alarms > 0 {
        tracing::info!(heartbeats, events, alarms, "Data retention deleted rows.");
    }
    Ok(())
}

pub async fn log_retention(store: &Store, env: &Env, now: Micros) -> Result<(), SettingsError> {
    let periods = retention_periods(store, env).await?;
    store
        .delete_expired_log_excerpts(now.minus(periods.logs))
        .await?;
    Ok(())
}

pub async fn bundle_retention(
    store: &Store,
    env: &Env,
    root: &BlobRoot,
    now: Micros,
) -> Result<(), SettingsError> {
    let periods = retention_periods(store, env).await?;
    let paths = store
        .delete_expired_diagnostic_bundles(now.minus(periods.bundles))
        .await?;
    delete_blobs(root, paths);
    Ok(())
}

pub async fn restore_purge(store: &Store, now: Micros) -> Result<(), SettingsError> {
    store.purge_expired_pending_restores(now).await?;
    Ok(())
}

pub async fn rollout_step(store: &Store, now: Micros) -> Result<(), SettingsError> {
    Ok(advance_all_rollouts(store, now).await?)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn daily(days: i64) -> Vec<(String, Micros)> {
        let start = Micros::from_sql_text("2026-06-01 12:00:00.000000").unwrap();
        (0..days)
            .map(|i| (i.to_string(), Micros(start.0 - i * 86_400 * Micros::SECOND)))
            .collect()
    }

    #[test]
    fn fourteen_days_plus_eight_further_weeks() {
        assert_eq!(backups_to_keep(&daily(200)).len(), 22);
        assert_eq!(backups_to_keep(&daily(10)).len(), 10);
    }

    #[test]
    fn a_day_keeps_its_newest_backup() {
        let at = |t: &str| Micros::from_sql_text(t).unwrap();
        let backups = vec![
            ("early".to_owned(), at("2026-06-01 01:00:00.000000")),
            ("late".to_owned(), at("2026-06-01 23:00:00.000000")),
        ];
        assert_eq!(backups_to_keep(&backups), HashSet::from(["late"]));
    }
}
