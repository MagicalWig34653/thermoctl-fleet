//! pydantic's lax coercions, used as `deserialize_with = "lax"`.

use serde::de::{Deserialize, Deserializer, Error};
use serde_json::Value;

use crate::{Date, DateTime, TimeOfDay};

pub(crate) trait Lax: Sized {
    fn lax(value: Value) -> Option<Self>;
}

pub(crate) fn lax<'de, D: Deserializer<'de>, T: Lax>(source: D) -> Result<T, D::Error> {
    T::lax(Value::deserialize(source)?).ok_or_else(|| D::Error::custom("invalid value"))
}

/// A field that must be present but may be `null`.
pub(crate) fn required<'de, D: Deserializer<'de>, T: Deserialize<'de>>(
    source: D,
) -> Result<Option<T>, D::Error> {
    Option::deserialize(source)
}

impl<T: Lax> Lax for Option<T> {
    fn lax(value: Value) -> Option<Self> {
        match value {
            Value::Null => Some(None),
            other => T::lax(other).map(Some),
        }
    }
}

fn integer(value: &Value) -> Option<i128> {
    match value {
        Value::Bool(flag) => Some(i128::from(*flag)),
        Value::Number(number) => {
            if let Some(exact) = number.as_i64() {
                Some(exact.into())
            } else if let Some(exact) = number.as_u64() {
                Some(exact.into())
            } else {
                let float = number.as_f64()?;
                (float.fract() == 0.0 && float.abs() < 9_223_372_036_854_775_808.0)
                    .then_some(float as i128)
            }
        }
        Value::String(text) => integer_from_str(text),
        _ => None,
    }
}

/// Accepts what pydantic accepts: surrounding white space, a sign, single
/// underscores between digits, redundant leading zeros and a `.000` suffix.
fn integer_from_str(text: &str) -> Option<i128> {
    let text = text.trim();
    let (sign, mut rest) = match text.as_bytes().first()? {
        b'-' => (-1, &text[1..]),
        b'+' => (1, &text[1..]),
        _ => (1, text),
    };
    let had_zero = rest.starts_with('0');
    let mut dangling = false;
    if had_zero {
        let kept = rest.trim_start_matches(['0', '_']);
        dangling = rest[..rest.len() - kept.len()].ends_with('_');
        rest = kept;
    }
    // pydantic reads a sign that follows leading zeros: `0-5` is -5.
    let (sign, rest) = match rest.strip_prefix('-') {
        Some(negated) if had_zero && sign == 1 => {
            let number = negated.replace('_', "");
            let canonical = number
                .split('.')
                .next()
                .is_some_and(|w| w == "0" || !w.starts_with('0'));
            if !number.starts_with(|c: char| c.is_ascii_digit())
                || negated.ends_with('_')
                || negated.contains("__")
                || !canonical
            {
                return None;
            }
            (-1, negated.trim_start_matches('_'))
        }
        _ => (sign, rest),
    };
    let (whole, zeros) = match rest.split_once('.') {
        Some((whole, zeros)) => (whole, Some(zeros)),
        None => (rest, None),
    };
    if zeros.is_some_and(|z| z.is_empty() || z.bytes().any(|b| b != b'0')) {
        return None;
    }
    if whole.is_empty() {
        return (had_zero && !dangling).then_some(0);
    }
    let grouped = whole
        .split('_')
        .all(|group| !group.is_empty() && group.bytes().all(|b| b.is_ascii_digit()));
    if !grouped {
        return None;
    }
    let number: i128 = whole.replace('_', "").parse().ok()?;
    Some(sign * number)
}

macro_rules! lax_integer {
    ($($type:ty),+) => {$(
        impl Lax for $type {
            fn lax(value: Value) -> Option<Self> {
                integer(&value)?.try_into().ok()
            }
        }
    )+};
}

lax_integer!(u8, u16, u32, u64, i64);

impl Lax for f64 {
    fn lax(value: Value) -> Option<Self> {
        match value {
            Value::Bool(flag) => Some(f64::from(u8::from(flag))),
            Value::Number(number) => number.as_f64(),
            Value::String(text) => {
                // Underscores are only tolerated without surrounding space.
                text.trim().parse().ok().or_else(|| {
                    let grouped =
                        !text.starts_with('_') && !text.ends_with('_') && !text.contains("__");
                    grouped
                        .then(|| text.replace('_', "").parse().ok())
                        .flatten()
                })
            }
            _ => None,
        }
    }
}

impl Lax for bool {
    fn lax(value: Value) -> Option<Self> {
        match value {
            Value::Bool(flag) => Some(flag),
            Value::Number(number) => match number.as_f64()? {
                0.0 => Some(false),
                1.0 => Some(true),
                _ => None,
            },
            Value::String(text) => match text.to_ascii_lowercase().as_str() {
                "1" | "true" | "t" | "yes" | "y" | "on" => Some(true),
                "0" | "false" | "f" | "no" | "n" | "off" => Some(false),
                _ => None,
            },
            _ => None,
        }
    }
}

impl Lax for DateTime {
    fn lax(value: Value) -> Option<Self> {
        match value {
            Value::Number(number) => DateTime::from_unix(number.as_f64()?),
            Value::String(text) => DateTime::parse(&text),
            _ => None,
        }
    }
}

impl Lax for TimeOfDay {
    fn lax(value: Value) -> Option<Self> {
        match value {
            Value::Number(number) => TimeOfDay::from_seconds(number.as_f64()?),
            Value::String(text) => TimeOfDay::parse(&text),
            _ => None,
        }
    }
}

impl Lax for Date {
    fn lax(value: Value) -> Option<Self> {
        match value {
            Value::Number(number) => Date::from_midnight(DateTime::from_unix(number.as_f64()?)?),
            Value::String(text) => Date::parse(&text),
            _ => None,
        }
    }
}
