//! Date and time values with pydantic's input grammar and output format.

use std::fmt;

use jiff::Timestamp;
use jiff::civil;
use jiff::tz::Offset;
use serde::{Deserialize, Deserializer, Serialize, Serializer};

use crate::lax::lax;

/// Numbers beyond this are milliseconds, not seconds.
const MILLISECONDS_FROM: f64 = 2e10;

/// A date and time, with or without a UTC offset (pydantic's `datetime`;
/// `AwareDatetime` fields additionally require the offset).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DateTime {
    local: civil::DateTime,
    offset_minutes: Option<i16>,
}

impl DateTime {
    pub fn local(&self) -> civil::DateTime {
        self.local
    }

    pub fn offset_minutes(&self) -> Option<i16> {
        self.offset_minutes
    }

    pub fn is_aware(&self) -> bool {
        self.offset_minutes.is_some()
    }

    /// The instant in UTC, with microsecond precision.
    pub fn utc(instant: Timestamp) -> Option<Self> {
        let micros = Timestamp::from_microsecond(instant.as_microsecond()).ok()?;
        let local = Offset::UTC.to_datetime(micros);
        (local.year() >= 1).then_some(Self {
            local,
            offset_minutes: Some(0),
        })
    }

    /// `None` for a value without offset: it does not name an instant.
    pub fn instant(&self) -> Option<Timestamp> {
        let seconds = i32::from(self.offset_minutes?) * 60;
        Offset::from_seconds(seconds)
            .ok()?
            .to_timestamp(self.local)
            .ok()
    }

    /// Microseconds since the epoch, comparable between aware values.
    pub(crate) fn epoch_micros(&self) -> Option<i128> {
        let offset = i128::from(self.offset_minutes?) * 60_000_000;
        let utc = Offset::UTC.to_timestamp(self.local).ok()?;
        Some(i128::from(utc.as_microsecond()) - offset)
    }

    /// Whole and fraction are rounded apart, as pydantic does, so that large
    /// values keep their microseconds; the fraction counts up from the floor.
    pub(crate) fn from_unix(number: f64) -> Option<Self> {
        let per_unit: i64 = if number.abs() > MILLISECONDS_FROM {
            1_000
        } else {
            1_000_000
        };
        if !number.is_finite() || number.abs() >= 1e18 {
            return None;
        }
        let whole = number.floor();
        let micros = (whole as i64)
            .checked_mul(per_unit)?
            .checked_add(((number - whole) * per_unit as f64).round() as i64)?;
        Self::utc(Timestamp::from_microsecond(micros).ok()?)
    }

    pub(crate) fn parse(text: &str) -> Option<Self> {
        if let Some(number) = plain_number(text) {
            return Self::from_unix(number);
        }
        let date = parse_date(text.get(..10)?)?;
        let rest = &text[10..];
        if rest.is_empty() {
            return Some(Self {
                local: date.to_datetime(civil::Time::midnight()),
                offset_minutes: None,
            });
        }
        let time = rest.strip_prefix(['T', 't', ' ', '_'])?;
        let (time, offset_minutes) = parse_time(time)?;
        Some(Self {
            local: date.to_datetime(time),
            offset_minutes,
        })
    }
}

impl fmt::Display for DateTime {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let date = self.local.date();
        write!(
            f,
            "{:04}-{:02}-{:02}T",
            date.year(),
            date.month(),
            date.day()
        )?;
        write_time(f, self.local.time(), self.offset_minutes)
    }
}

/// A time of day, optionally with an offset (pydantic's `time`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TimeOfDay {
    time: civil::Time,
    offset_minutes: Option<i16>,
}

impl TimeOfDay {
    pub fn time(&self) -> civil::Time {
        self.time
    }

    pub fn offset_minutes(&self) -> Option<i16> {
        self.offset_minutes
    }

    pub(crate) fn from_seconds(seconds: f64) -> Option<Self> {
        if !(0.0..86_400.0).contains(&seconds) {
            return None;
        }
        // Whole and fraction apart, as in `DateTime::from_unix`.
        let micros = seconds.floor() as i64 * 1_000_000 + (seconds.fract() * 1e6).round() as i64;
        if micros >= 86_400_000_000 {
            return None;
        }
        let instant = Timestamp::from_microsecond(micros).ok()?;
        Some(Self {
            time: Offset::UTC.to_datetime(instant).time(),
            offset_minutes: Some(0),
        })
    }

    pub(crate) fn parse(text: &str) -> Option<Self> {
        let (time, offset_minutes) = parse_time(text)?;
        Some(Self {
            time,
            offset_minutes,
        })
    }
}

impl fmt::Display for TimeOfDay {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write_time(f, self.time, self.offset_minutes)
    }
}

/// A calendar date (pydantic's `date`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Date(civil::Date);

impl Date {
    pub fn date(&self) -> civil::Date {
        self.0
    }

    pub(crate) fn from_midnight(value: DateTime) -> Option<Self> {
        (value.local.time() == civil::Time::midnight()).then(|| Self(value.local.date()))
    }

    pub(crate) fn parse(text: &str) -> Option<Self> {
        Self::from_midnight(DateTime::parse(text)?)
    }
}

impl fmt::Display for Date {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{:04}-{:02}-{:02}",
            self.0.year(),
            self.0.month(),
            self.0.day()
        )
    }
}

macro_rules! text_serde {
    ($($type:ty),+) => {$(
        impl Serialize for $type {
            fn serialize<S: Serializer>(&self, target: S) -> Result<S::Ok, S::Error> {
                target.collect_str(self)
            }
        }

        impl<'de> Deserialize<'de> for $type {
            fn deserialize<D: Deserializer<'de>>(source: D) -> Result<Self, D::Error> {
                lax(source)
            }
        }
    )+};
}

text_serde!(DateTime, TimeOfDay, Date);

fn write_time(
    f: &mut fmt::Formatter<'_>,
    time: civil::Time,
    offset_minutes: Option<i16>,
) -> fmt::Result {
    write!(
        f,
        "{:02}:{:02}:{:02}",
        time.hour(),
        time.minute(),
        time.second()
    )?;
    let micros = time.subsec_nanosecond() / 1000;
    if micros != 0 {
        write!(f, ".{micros:06}")?;
    }
    match offset_minutes {
        None => Ok(()),
        Some(0) => f.write_str("Z"),
        Some(offset) => {
            let sign = if offset < 0 { '-' } else { '+' };
            let offset = offset.unsigned_abs();
            write!(f, "{sign}{:02}:{:02}", offset / 60, offset % 60)
        }
    }
}

/// A Unix timestamp written as a string: `[+-]digits`, or with a point also
/// a fraction and exponent.
fn plain_number(text: &str) -> Option<f64> {
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    let (whole, rest) = digits.split_once('.').unwrap_or((digits, ""));
    let plain = whole.bytes().all(|b| b.is_ascii_digit())
        && rest
            .bytes()
            .all(|b| b.is_ascii_digit() || b"eE+-".contains(&b));
    if plain { text.parse().ok() } else { None }
}

fn number(text: &str) -> Option<i16> {
    text.bytes()
        .all(|b| b.is_ascii_digit())
        .then(|| text.parse().ok())
        .flatten()
}

fn parse_date(text: &str) -> Option<civil::Date> {
    let bytes = text.as_bytes();
    if bytes.len() != 10 || bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let year = number(text.get(..4)?)?;
    let month = number(text.get(5..7)?)?.try_into().ok()?;
    let day = number(text.get(8..)?)?.try_into().ok()?;
    if year < 1 {
        return None;
    }
    civil::Date::new(year, month, day).ok()
}

/// `HH:MM[:SS[.f]][Z|±HH:MM|±HHMM]`; digits beyond microseconds are dropped.
fn parse_time(text: &str) -> Option<(civil::Time, Option<i16>)> {
    let two = |range| number(text.get(range)?).and_then(|n| i8::try_from(n).ok());
    let colon = |at| text.as_bytes().get(at) == Some(&b':');
    if !colon(2) {
        return None;
    }
    let (hour, minute) = (two(0..2)?, two(3..5)?);
    let (mut second, mut nanos, mut at) = (0, 0, 5);
    if colon(5) {
        second = two(6..8)?;
        at = 8;
        if matches!(text.as_bytes().get(at), Some(b'.' | b',')) {
            let fraction = &text[at + 1..];
            let digits = fraction.bytes().take_while(u8::is_ascii_digit).count();
            if digits == 0 {
                return None;
            }
            let micros: i32 = format!("{:0<6}", &fraction[..digits.min(6)]).parse().ok()?;
            nanos = micros * 1000;
            at += 1 + digits;
        }
    }
    if second > 59 {
        return None;
    }
    let time = civil::Time::new(hour, minute, second, nanos).ok()?;
    let zone = &text[at..];
    let offset = match zone {
        "" => None,
        "Z" | "z" => Some(0),
        _ => {
            let (sign, rest) = if let Some(rest) = zone.strip_prefix('+') {
                (1, rest)
            } else {
                (-1, zone.strip_prefix(['-', '\u{2212}'])?)
            };
            let (hours, minutes) = match rest.len() {
                4 => (rest.get(..2)?, rest.get(2..)?),
                5 if rest.as_bytes()[2] == b':' => (rest.get(..2)?, rest.get(3..)?),
                _ => return None,
            };
            let (hours, minutes) = (number(hours)?, number(minutes)?);
            if hours > 23 || minutes > 59 {
                return None;
            }
            Some(sign * (hours * 60 + minutes))
        }
    };
    Some((time, offset))
}
