//! Instants as the database holds them: naive UTC with microseconds.

use std::time::Duration;

use jiff::Timestamp;
use jiff::civil;
use jiff::tz::{Offset, TimeZone};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Micros(pub i64);

impl Micros {
    pub const SECOND: i64 = 1_000_000;

    pub fn now() -> Self {
        Self(Timestamp::now().as_microsecond())
    }

    /// Saturates, so that a configured period can never panic.
    pub fn plus(self, duration: Duration) -> Self {
        Self(self.0.saturating_add(micros(duration)))
    }

    pub fn minus(self, duration: Duration) -> Self {
        Self(self.0.saturating_sub(micros(duration)))
    }

    /// `None` outside the years jiff can hold.
    pub fn civil(self) -> Option<civil::DateTime> {
        let instant = Timestamp::from_microsecond(self.0).ok()?;
        Some(Offset::UTC.to_datetime(instant))
    }

    /// A civil value read as UTC.
    pub fn from_civil(value: civil::DateTime) -> Option<Self> {
        let instant = Offset::UTC.to_timestamp(value).ok()?;
        Some(Self(instant.as_microsecond()))
    }

    /// SQLAlchemy's text form for SQLite: `YYYY-MM-DD HH:MM:SS.ffffff`.
    pub fn to_sql_text(self) -> String {
        match self.civil() {
            Some(t) => format!(
                "{:04}-{:02}-{:02} {:02}:{:02}:{:02}.{:06}",
                t.year(),
                t.month(),
                t.day(),
                t.hour(),
                t.minute(),
                t.second(),
                t.subsec_nanosecond() / 1000
            ),
            None => String::new(),
        }
    }

    pub fn from_sql_text(text: &str) -> Option<Self> {
        Self::from_civil(text.replacen(' ', "T", 1).parse().ok()?)
    }

    /// The wire value (`...Z`).
    pub fn wire(self) -> Option<fleet_protocol::DateTime> {
        fleet_protocol::DateTime::utc(Timestamp::from_microsecond(self.0).ok()?)
    }

    /// `datetime.isoformat()` of the aware value: `...+00:00`.
    pub fn isoformat_utc(self) -> String {
        format!("{}+00:00", self.isoformat_naive())
    }

    /// `datetime.isoformat()` of the naive value.
    pub fn isoformat_naive(self) -> String {
        self.to_sql_text()
            .replacen(' ', "T", 1)
            .trim_end_matches(".000000")
            .to_owned()
    }

    /// The calendar day in Berlin.
    pub fn berlin_date(self) -> Option<civil::Date> {
        let instant = Timestamp::from_microsecond(self.0).ok()?;
        let zone = TimeZone::get("Europe/Berlin").ok()?;
        Some(zone.to_datetime(instant).date())
    }

    /// `%d.%m.%Y, %H:%M` in Berlin, as mail texts show it.
    pub fn berlin_text(self) -> Option<String> {
        self.local_text("Europe/Berlin")
    }

    /// The same in the time zone `name`; `None` for a name nobody knows.
    pub fn local_text(self, name: &str) -> Option<String> {
        let instant = Timestamp::from_microsecond(self.0).ok()?;
        let zone = TimeZone::get(name).ok()?;
        let t = zone.to_datetime(instant);
        Some(format!(
            "{:02}.{:02}.{:04}, {:02}:{:02} Uhr",
            t.day(),
            t.month(),
            t.year(),
            t.hour(),
            t.minute()
        ))
    }
}

fn micros(duration: Duration) -> i64 {
    i64::try_from(duration.as_micros()).unwrap_or(i64::MAX)
}

/// The instant a protocol value names; a value without offset counts as UTC.
pub fn naive_utc(value: &fleet_protocol::DateTime) -> Option<Micros> {
    match value.instant() {
        Some(instant) => Some(Micros(instant.as_microsecond())),
        None => Micros::from_civil(value.local()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sql_text_is_what_sqlalchemy_writes() {
        let t = Micros::from_sql_text("2026-03-01 04:05:06.000007").unwrap();
        assert_eq!(t.to_sql_text(), "2026-03-01 04:05:06.000007");
        let whole = Micros::from_sql_text("2026-03-01 04:05:06").unwrap();
        assert_eq!(whole.to_sql_text(), "2026-03-01 04:05:06.000000");
        assert_eq!(whole.isoformat_utc(), "2026-03-01T04:05:06+00:00");
    }

    #[test]
    fn berlin_day_and_time_follow_summer_time() {
        let late = Micros::from_sql_text("2026-07-01 22:30:00.000000").unwrap();
        assert_eq!(late.berlin_date().unwrap().to_string(), "2026-07-02");
        assert_eq!(late.berlin_text().unwrap(), "02.07.2026, 00:30 Uhr");
    }
}
