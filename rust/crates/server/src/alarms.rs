//! Section 8's alarm rules (`fleet/alarms.py`): exactly one alarm per outage
//! and kind, and one all-clear.

use std::sync::Arc;
use std::time::Duration;

use fleet_protocol::Heartbeat;

use crate::db::Result;
use crate::notify::Notifiers;
use crate::store::{AlarmRow, Store};
use crate::time::{Micros, naive_utc};

const ABSENCE_THRESHOLD: Duration = Duration::from_secs(6 * 60);
/// Three control cycles of thermoctl's default 60 s.
const STALLED_AFTER_S: u64 = 3 * 60;
const FAULT_OPEN_THRESHOLD_S: i64 = 2 * 3600;
const BATTERY_LOW_PERCENT: u8 = 20;
const DISK_FULL_BELOW_PERCENT: u8 = 10;
const CLOCK_DRIFT_LIMIT_S: f64 = 60.0;
const SIGNAL_WEAK_BELOW: u8 = 30;
const SIGNAL_WEAK_DAYS: i64 = 3;
const VERSION_GAP_LIMIT: u64 = 2;
const DAY_US: i64 = 86_400 * Micros::SECOND;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AlarmKind {
    NotReporting,
    ThermoctlUnreachable,
    ControlStalled,
    FaultOpen,
    BatteryLow,
    DiskFull,
    ClockDrift,
    SignalWeak,
    VersionGap,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Urgency {
    High,
    Medium,
    Low,
}

impl Urgency {
    pub fn as_str(self) -> &'static str {
        match self {
            Urgency::High => "high",
            Urgency::Medium => "medium",
            Urgency::Low => "low",
        }
    }

    pub fn german(self) -> &'static str {
        match self {
            Urgency::High => "hoch",
            Urgency::Medium => "mittel",
            Urgency::Low => "niedrig",
        }
    }
}

/// The German wording of one alarm kind.
pub struct AlarmText {
    pub title: &'static str,
    pub cleared_title: &'static str,
    pub next_step: &'static str,
    pub mail_title: Option<&'static str>,
    pub mail_cleared_title: Option<&'static str>,
}

const fn text(
    title: &'static str,
    cleared_title: &'static str,
    next_step: &'static str,
) -> AlarmText {
    AlarmText {
        title,
        cleared_title,
        next_step,
        mail_title: None,
        mail_cleared_title: None,
    }
}

impl AlarmKind {
    pub const ALL: [AlarmKind; 9] = [
        AlarmKind::NotReporting,
        AlarmKind::ThermoctlUnreachable,
        AlarmKind::ControlStalled,
        AlarmKind::FaultOpen,
        AlarmKind::BatteryLow,
        AlarmKind::DiskFull,
        AlarmKind::ClockDrift,
        AlarmKind::SignalWeak,
        AlarmKind::VersionGap,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            AlarmKind::NotReporting => "not_reporting",
            AlarmKind::ThermoctlUnreachable => "thermoctl_unreachable",
            AlarmKind::ControlStalled => "control_stalled",
            AlarmKind::FaultOpen => "fault_open",
            AlarmKind::BatteryLow => "battery_low",
            AlarmKind::DiskFull => "disk_full",
            AlarmKind::ClockDrift => "clock_drift",
            AlarmKind::SignalWeak => "signal_weak",
            AlarmKind::VersionGap => "version_gap",
        }
    }

    pub fn urgency(self) -> Urgency {
        match self {
            AlarmKind::NotReporting
            | AlarmKind::ThermoctlUnreachable
            | AlarmKind::ControlStalled => Urgency::High,
            AlarmKind::FaultOpen | AlarmKind::DiskFull | AlarmKind::ClockDrift => Urgency::Medium,
            AlarmKind::BatteryLow | AlarmKind::SignalWeak | AlarmKind::VersionGap => Urgency::Low,
        }
    }

    pub fn texts(self) -> AlarmText {
        match self {
            AlarmKind::NotReporting => AlarmText {
                mail_title: Some("Wohnung meldet sich nicht"),
                mail_cleared_title: Some("Wohnung meldet sich wieder"),
                ..text(
                    "Meldet sich nicht",
                    "Meldet sich wieder",
                    "Bitte vor Ort Strom und Netzwerk der Basisstation prüfen.",
                )
            },
            AlarmKind::ThermoctlUnreachable => text(
                "Heizungssteuerung nicht erreichbar",
                "Heizungssteuerung wieder erreichbar",
                "Die Basisstation meldet sich, erreicht aber die Heizungssteuerung nicht. \
                 Bitte prüfen, ob die Heizungssteuerung auf der Basisstation läuft.",
            ),
            AlarmKind::ControlStalled => text(
                "Regelung steht",
                "Regelung läuft wieder",
                "Die Heizung wird gerade nicht mehr geregelt. Bitte prüfen, ob sie in der \
                 Wohnung warm wird, und die Basisstation einmal kurz vom Strom trennen.",
            ),
            AlarmKind::FaultOpen => text(
                "Störung seit über 2 Stunden offen",
                "Keine lange offene Störung mehr",
                "Bitte auf der Seite der Wohnung nachsehen, welche Störung offen ist, \
                 und sie vor Ort beheben.",
            ),
            AlarmKind::BatteryLow => text(
                "Batterie fast leer",
                "Batterie wieder in Ordnung",
                "Bitte bei der nächsten Batterierunde in der Wohnung die Batterie tauschen.",
            ),
            AlarmKind::DiskFull => text(
                "Speicher der Basisstation fast voll",
                "Wieder genug Speicher frei",
                "Auf der Basisstation sind weniger als 10 % Speicher frei. Bitte bald die Person \
                 informieren, die sich um die Technik kümmert.",
            ),
            AlarmKind::ClockDrift => text(
                "Uhr der Basisstation geht falsch",
                "Uhr der Basisstation geht wieder richtig",
                "Die Heizzeiten laufen dadurch zur falschen Zeit. Bitte das Netzwerk prüfen und \
                 die Basisstation einmal kurz vom Strom trennen.",
            ),
            AlarmKind::SignalWeak => text(
                "Funkempfang seit Tagen schwach",
                "Funkempfang wieder in Ordnung",
                "Bitte beim nächsten Besuch prüfen, ob ein Gerät weit von der Basisstation \
                 entfernt ist und ein Gerät mit Netzstecker dazwischen helfen würde.",
            ),
            AlarmKind::VersionGap => text(
                "Software veraltet",
                "Software wieder aktuell genug",
                "Diese Wohnung liegt mehr als zwei Versionen hinter anderen Wohnungen. Bitte die \
                 Person informieren, die sich um die Technik kümmert.",
            ),
        }
    }
}

/// What a channel is told; `place` is for mail readers only.
#[derive(Debug, Clone)]
pub struct AlarmNotification {
    pub apartment_id: String,
    pub kind: AlarmKind,
    pub urgency: Urgency,
    pub raised_at: Micros,
    pub cleared_at: Option<Micros>,
    pub place: Option<String>,
}

fn control_stalled(heartbeat: &Heartbeat) -> Option<bool> {
    let decision = heartbeat.control.as_ref()?.last_decision?;
    if !heartbeat.thermoctl.reachable {
        return None;
    }
    if heartbeat
        .system
        .uptime_s
        .is_some_and(|uptime| uptime <= STALLED_AFTER_S)
    {
        return None;
    }
    let age = naive_utc(&heartbeat.sent_at)?.0 - naive_utc(&decision)?.0;
    Some(age > (STALLED_AFTER_S as i64) * Micros::SECOND)
}

fn fault_open(heartbeat: &Heartbeat) -> Option<bool> {
    if !heartbeat.thermoctl.reachable {
        return None;
    }
    let sent_at = naive_utc(&heartbeat.sent_at)?;
    Some(heartbeat.open_faults.iter().any(|fault| {
        naive_utc(&fault.since)
            .is_some_and(|since| sent_at.0 - since.0 > FAULT_OPEN_THRESHOLD_S * Micros::SECOND)
    }))
}

fn battery_low(heartbeat: &Heartbeat) -> Option<bool> {
    let weakest = heartbeat.devices.as_ref()?.weakest_battery_percent?;
    Some(weakest < BATTERY_LOW_PERCENT)
}

/// The data partition counts where there is one: a read-only system partition
/// is always full.
fn disk_full(heartbeat: &Heartbeat) -> Option<bool> {
    let free = heartbeat
        .storage
        .as_ref()
        .and_then(|s| s.data_free_percent)
        .or(heartbeat.system.disk_free_percent)?;
    Some(free < DISK_FULL_BELOW_PERCENT)
}

fn clock_drift(heartbeat: &Heartbeat) -> Option<bool> {
    Some(heartbeat.system.clock_drift_s?.abs() > CLOCK_DRIFT_LIMIT_S)
}

/// `v?MAJOR.MINOR[.PATCH]` at the start of the text.
fn version_parts(version: Option<&str>) -> Option<[u64; 3]> {
    fn number(text: &str) -> Option<(u64, &str)> {
        let end = text
            .find(|c: char| !c.is_ascii_digit())
            .unwrap_or(text.len());
        let (digits, rest) = text.split_at(end);
        if digits.is_empty() {
            return None;
        }
        Some((digits.parse().unwrap_or(u64::MAX), rest))
    }
    let text = version?;
    let text = text.strip_prefix('v').unwrap_or(text);
    let (major, rest) = number(text)?;
    let (minor, rest) = number(rest.strip_prefix('.')?)?;
    let patch = rest
        .strip_prefix('.')
        .and_then(number)
        .map_or(0, |(patch, _)| patch);
    Some([major, minor, patch])
}

fn version_distance(own: Option<&str>, newest: Option<&str>) -> Option<u64> {
    let (mine, latest) = (version_parts(own)?, version_parts(newest)?);
    if latest <= mine {
        return Some(0);
    }
    mine.iter()
        .zip(latest)
        .find(|(a, b)| **a != *b)
        .map(|(a, b)| b.saturating_sub(*a))
}

#[derive(Default)]
struct NewestVersions {
    agent: Option<String>,
    thermoctl: Option<String>,
}

impl NewestVersions {
    fn take(&mut self, heartbeat: &Heartbeat) {
        fn newer(slot: &mut Option<String>, version: Option<&str>) {
            if version_parts(version).is_some()
                && version_parts(version) > version_parts(slot.as_deref())
            {
                *slot = version.map(str::to_owned);
            }
        }
        newer(&mut self.agent, Some(&heartbeat.agent));
        newer(&mut self.thermoctl, heartbeat.thermoctl.version.as_deref());
    }
}

fn version_gap(heartbeat: &Heartbeat, newest: &NewestVersions) -> Option<bool> {
    let distances = [
        version_distance(Some(&heartbeat.agent), newest.agent.as_deref()),
        version_distance(
            heartbeat.thermoctl.version.as_deref(),
            newest.thermoctl.as_deref(),
        ),
    ];
    if distances.iter().flatten().any(|&d| d > VERSION_GAP_LIMIT) {
        return Some(true);
    }
    if distances.contains(&None) {
        None
    } else {
        Some(false)
    }
}

struct Check<'a> {
    store: &'a Store,
    notifiers: &'a Notifiers,
    now: Micros,
}

impl Check<'_> {
    async fn signal_weak(
        &self,
        apartment: &str,
        heartbeat: &Heartbeat,
        received_at: Micros,
        is_open: bool,
    ) -> Result<Option<bool>> {
        let Some(worst) = heartbeat
            .devices
            .as_ref()
            .and_then(|d| d.worst_signal_quality)
        else {
            return Ok(None);
        };
        if worst >= SIGNAL_WEAK_BELOW {
            return Ok(Some(false));
        }
        if is_open {
            return Ok(Some(true));
        }
        let mut days: std::collections::HashSet<i64> = Default::default();
        // One day further back: proof needs a weak reading at least that old.
        let since = Micros(received_at.0 - (SIGNAL_WEAK_DAYS + 1) * DAY_US);
        for (at, value) in self.store.signal_readings(apartment, since).await? {
            if value >= SIGNAL_WEAK_BELOW {
                return Ok(None);
            }
            let day = (received_at.0 - at.0).div_euclid(DAY_US);
            if day >= SIGNAL_WEAK_DAYS {
                return Ok((days.len() as i64 == SIGNAL_WEAK_DAYS).then_some(true));
            }
            days.insert(day);
        }
        Ok(None)
    }

    /// Tries every channel; the message counts as sent only if all succeed.
    async fn send(&self, notification: AlarmNotification) -> bool {
        let notification = Arc::new(notification);
        let mut all_succeeded = true;
        for notifier in self.notifiers {
            let (notifier, message) = (notifier.clone(), notification.clone());
            let result = tokio::task::spawn_blocking(move || notifier.notify(&message)).await;
            let failure = match result {
                Ok(Ok(())) => continue,
                Ok(Err(error)) => error,
                Err(_) => "the channel crashed".to_owned(),
            };
            all_succeeded = false;
            tracing::error!(
                apartment = notification.apartment_id,
                kind = notification.kind.as_str(),
                "Notifier failed: {failure}"
            );
        }
        all_succeeded
    }

    async fn notification(
        &self,
        alarm: &AlarmRow,
        cleared_at: Option<Micros>,
    ) -> Result<Option<AlarmNotification>> {
        // An unknown kind (a newer server's alarm) is left alone.
        let Some(kind) = AlarmKind::ALL
            .into_iter()
            .find(|k| k.as_str() == alarm.kind)
        else {
            return Ok(None);
        };
        let urgency = [Urgency::High, Urgency::Medium, Urgency::Low]
            .into_iter()
            .find(|u| u.as_str() == alarm.urgency)
            .unwrap_or_else(|| kind.urgency());
        Ok(Some(AlarmNotification {
            apartment_id: alarm.apartment_id.clone(),
            kind,
            urgency,
            raised_at: alarm.raised_at,
            cleared_at,
            place: Some(self.store.apartment_place(&alarm.apartment_id).await?),
        }))
    }

    async fn notify_raise(&self, alarm: &AlarmRow) -> Result<()> {
        if let Some(notification) = self.notification(alarm, None).await?
            && self.send(notification).await
        {
            self.store.mark_alarm_raise_notified(alarm.id).await?;
        }
        Ok(())
    }

    async fn notify_clear(&self, alarm: &AlarmRow, cleared_at: Micros) -> Result<()> {
        if let Some(notification) = self.notification(alarm, Some(cleared_at)).await?
            && self.send(notification).await
        {
            self.store.mark_alarm_clear_notified(alarm.id).await?;
        }
        Ok(())
    }

    /// The condition holds: open the alarm, or repeat a message that failed.
    async fn absent(
        &self,
        apartment: &str,
        kind: AlarmKind,
        latest: Option<&AlarmRow>,
    ) -> Result<()> {
        match latest {
            Some(alarm) if alarm.cleared_at.is_none() => {
                if !alarm.raise_notified {
                    self.notify_raise(alarm).await?;
                }
            }
            _ => {
                let raised = self
                    .store
                    .raise_alarm(apartment, kind.as_str(), kind.urgency().as_str(), self.now)
                    .await?;
                // `None`: another run opened it, and that run notifies.
                if let Some(alarm) = raised {
                    self.notify_raise(&alarm).await?;
                }
            }
        }
        Ok(())
    }

    async fn present(&self, latest: Option<&AlarmRow>, received_at: Micros) -> Result<()> {
        let Some(alarm) = latest else {
            return Ok(());
        };
        match alarm.cleared_at {
            None => {
                // Only a heartbeat that arrived after the alarm clears it; a
                // clock jumping backwards must not.
                if received_at <= alarm.raised_at || self.now < alarm.raised_at {
                    return Ok(());
                }
                self.store.clear_alarm(alarm.id, self.now).await?;
                self.notify_clear(alarm, self.now).await
            }
            Some(cleared_at) if !alarm.clear_notified => self.notify_clear(alarm, cleared_at).await,
            Some(_) => Ok(()),
        }
    }

    /// Ends the open alarms of an apartment out of operation.
    async fn end_alarms(&self, apartment: &str) -> Result<()> {
        for kind in AlarmKind::ALL {
            let Some(alarm) = self.store.latest_alarm(apartment, kind.as_str()).await? else {
                continue;
            };
            match alarm.cleared_at {
                None => {
                    let cleared_at = self.now.max(alarm.raised_at);
                    self.store.clear_alarm(alarm.id, cleared_at).await?;
                    self.notify_clear(&alarm, cleared_at).await?;
                }
                Some(cleared_at) if !alarm.clear_notified => {
                    self.notify_clear(&alarm, cleared_at).await?;
                }
                Some(_) => {}
            }
        }
        Ok(())
    }

    /// The rules read from the newest heartbeat.
    async fn latest_heartbeat_rules(
        &self,
        apartment: &str,
        received_at: Micros,
        newest: &NewestVersions,
    ) -> Result<()> {
        let Some(latest) = self.store.latest_heartbeat(apartment).await? else {
            return Ok(());
        };
        let heartbeat = &latest.heartbeat;
        let signal_alarm = self
            .store
            .latest_alarm(apartment, AlarmKind::SignalWeak.as_str())
            .await?;
        let signal = self
            .signal_weak(
                apartment,
                heartbeat,
                latest.received_at,
                signal_alarm.is_some_and(|a| a.cleared_at.is_none()),
            )
            .await?;
        let checks = [
            (
                AlarmKind::ThermoctlUnreachable,
                Some(!heartbeat.thermoctl.reachable),
            ),
            (AlarmKind::ControlStalled, control_stalled(heartbeat)),
            (AlarmKind::FaultOpen, fault_open(heartbeat)),
            (AlarmKind::BatteryLow, battery_low(heartbeat)),
            (AlarmKind::DiskFull, disk_full(heartbeat)),
            (AlarmKind::ClockDrift, clock_drift(heartbeat)),
            (AlarmKind::VersionGap, version_gap(heartbeat, newest)),
            (AlarmKind::SignalWeak, signal),
        ];
        for (kind, is_bad) in checks {
            let alarm = self.store.latest_alarm(apartment, kind.as_str()).await?;
            match is_bad {
                // Cannot tell: neither alarm nor all-clear, but a failed
                // all-clear is still owed.
                None => {
                    if let Some(alarm) = alarm.filter(|a| a.cleared_at.is_some()) {
                        self.present(Some(&alarm), received_at).await?;
                    }
                }
                Some(true) => self.absent(apartment, kind, alarm.as_ref()).await?,
                Some(false) => self.present(alarm.as_ref(), received_at).await?,
            }
        }
        Ok(())
    }
}

/// One run of all alarm rules.
pub async fn check_alarms(store: &Store, now: Micros, notifiers: &Notifiers) -> Result<()> {
    let check = Check {
        store,
        notifiers,
        now,
    };
    let inactive = store.inactive_apartments().await?;
    let apartments = store.apartment_ids().await?;
    let mut newest = NewestVersions::default();
    for apartment in &apartments {
        if inactive.contains_key(apartment) {
            continue;
        }
        if let Some(latest) = store.latest_heartbeat(apartment).await? {
            newest.take(&latest.heartbeat);
        }
    }
    for apartment in &apartments {
        if inactive.contains_key(apartment) {
            check.end_alarms(apartment).await?;
            continue;
        }
        // An apartment that never reported is not alarmed.
        let Some(received_at) = store.latest_received_at(apartment).await? else {
            continue;
        };
        // A newly assigned gateway gets the same grace time first.
        let assigned_at = store
            .current_assignment(apartment)
            .await?
            .map_or(received_at, |a| a.started_at);
        let kind = AlarmKind::NotReporting;
        let alarm = store.latest_alarm(apartment, kind.as_str()).await?;
        if now.minus(ABSENCE_THRESHOLD) > received_at.max(assigned_at) {
            check.absent(apartment, kind, alarm.as_ref()).await?;
        } else {
            check.present(alarm.as_ref(), received_at).await?;
            if received_at >= assigned_at {
                check
                    .latest_heartbeat_rules(apartment, received_at, &newest)
                    .await?;
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_distance_counts_at_the_first_difference() {
        assert_eq!(version_distance(Some("1.2.0"), Some("1.5.0")), Some(3));
        assert_eq!(version_distance(Some("v1.9"), Some("2.0.0")), Some(1));
        assert_eq!(version_distance(Some("2.0.0"), Some("1.0.0")), Some(0));
        assert_eq!(version_distance(Some("dev"), Some("1.0.0")), None);
        assert_eq!(version_distance(Some("1.0.0-rc1"), Some("1.0.0")), Some(0));
    }
}
