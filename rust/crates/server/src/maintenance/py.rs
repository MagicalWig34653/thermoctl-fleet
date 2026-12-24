//! Python behaviour the port has to reproduce: string stripping, `float()`,
//! `timedelta(hours=...)`, `repr()` and the text of `json.dumps`.

use std::io;

use serde::Serialize;

fn is_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}

/// `str.strip()`.
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// `float(text)`, for ASCII digits.
pub fn float(text: &str) -> Option<f64> {
    let text = strip(text);
    let bytes = text.as_bytes();
    // An underscore only between two digits.
    for (i, &b) in bytes.iter().enumerate() {
        if b == b'_' {
            let digit =
                |j: Option<usize>| j.and_then(|j| bytes.get(j)).is_some_and(u8::is_ascii_digit);
            if !digit(i.checked_sub(1)) || !digit(Some(i + 1)) {
                return None;
            }
        }
    }
    text.replace('_', "").parse().ok()
}

/// The largest `timedelta` is just below this many hours.
const HOURS_OVERFLOW: f64 = 2.4e10;

/// Microseconds of `timedelta(hours=hours)`; `None` where Python raises
/// `OverflowError`. `hours` is finite.
pub fn hours_to_micros(hours: f64) -> Option<i128> {
    if hours.abs() >= HOURS_OVERFLOW {
        return None;
    }
    let whole = hours.trunc();
    let fraction = (hours - whole) * 3.6e9;
    let mut total = whole as i128 * 3_600_000_000 + fraction.trunc() as i128;
    let left = fraction - fraction.trunc();
    // Round half even on the total.
    if left.abs() > 0.5 || (left.abs() == 0.5 && total % 2 != 0) {
        total += if left > 0.0 { 1 } else { -1 };
    }
    Some(total)
}

/// `repr(text)`.
pub fn repr(text: &str) -> String {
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
            c if printable(c) => out.push(c),
            c => {
                let code = u32::from(c);
                out.push_str(&match code {
                    0..=0xff => format!("\\x{code:02x}"),
                    0x100..=0xffff => format!("\\u{code:04x}"),
                    _ => format!("\\U{code:08x}"),
                });
            }
        }
    }
    out.push(quote);
    out
}

/// `str.isprintable`, as far as the standard library tells. It escapes
/// combining marks, which Python prints: the common blocks are named here,
/// marks of other scripts stay escaped.
fn printable(c: char) -> bool {
    if c.is_ascii() {
        return c == ' ' || c.is_ascii_graphic();
    }
    if matches!(c,
        '\u{300}'..='\u{36f}' | '\u{1ab0}'..='\u{1abe}' | '\u{1dc0}'..='\u{1dff}'
        | '\u{20d0}'..='\u{20f0}' | '\u{fe00}'..='\u{fe0f}' | '\u{fe20}'..='\u{fe2f}')
    {
        return true;
    }
    !c.is_whitespace() && c.escape_debug().len() == 1
}

/// `json.dumps(value, ensure_ascii=False)`: fields in declaration order,
/// `", "` and `": "` as separators.
pub fn json_dumps(value: &impl Serialize) -> serde_json::Result<String> {
    let mut out = Vec::new();
    value.serialize(&mut serde_json::Serializer::with_formatter(
        &mut out, Python,
    ))?;
    String::from_utf8(out).map_err(serde::ser::Error::custom)
}

struct Python;

fn separator<W: ?Sized + io::Write>(writer: &mut W, first: bool) -> io::Result<()> {
    if first {
        Ok(())
    } else {
        writer.write_all(b", ")
    }
}

impl serde_json::ser::Formatter for Python {
    fn begin_array_value<W: ?Sized + io::Write>(
        &mut self,
        writer: &mut W,
        first: bool,
    ) -> io::Result<()> {
        separator(writer, first)
    }

    fn begin_object_key<W: ?Sized + io::Write>(
        &mut self,
        writer: &mut W,
        first: bool,
    ) -> io::Result<()> {
        separator(writer, first)
    }

    fn begin_object_value<W: ?Sized + io::Write>(&mut self, writer: &mut W) -> io::Result<()> {
        writer.write_all(b": ")
    }

    fn write_f64<W: ?Sized + io::Write>(&mut self, writer: &mut W, value: f64) -> io::Result<()> {
        writer.write_all(float_repr(value).as_bytes())
    }
}

fn float_repr(value: f64) -> String {
    let size = value.abs();
    if size != 0.0 && !(1e-4..1e16).contains(&size) {
        let text = format!("{value:e}");
        if let Some((mantissa, exponent)) = text.split_once('e') {
            let (sign, digits) = match exponent.strip_prefix('-') {
                Some(digits) => ('-', digits),
                None => ('+', exponent),
            };
            return format!("{mantissa}e{sign}{digits:0>2}");
        }
    }
    let text = value.to_string();
    if text.contains('.') {
        text
    } else {
        format!("{text}.0")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // Every expectation is what CPython 3.14 prints for the same input.
    #[test]
    fn follows_python() {
        assert_eq!(strip("\u{1c} a b \u{3000}\n"), "a b");
        assert_eq!(float(" 1_000 "), Some(1000.0));
        assert_eq!(float("+.5"), Some(0.5));
        assert_eq!(float("1_"), None);
        assert_eq!(float("1__0"), None);
        assert_eq!(float("0x10"), None);
        assert!(float("-Infinity").unwrap().is_infinite());
        assert_eq!(hours_to_micros(0.5), Some(1_800_000_000));
        assert_eq!(hours_to_micros(1e-9), Some(4));
        assert_eq!(hours_to_micros(1e-12), Some(0));
        assert_eq!(hours_to_micros(-1.0), Some(-3_600_000_000));
        assert_eq!(hours_to_micros(1.000_000_000_1), Some(3_600_000_000));
        assert_eq!(hours_to_micros(1e11), None);
        assert_eq!(repr("a'b"), "\"a'b\"");
        assert_eq!(
            repr("ü\u{301}\n\u{a0}\u{200b}\u{7f}"),
            "'ü\u{301}\\n\\xa0\\u200b\\x7f'"
        );
        assert_eq!(
            json_dumps(&(1e16, 1e-7, 40.0, 0.42, "ü")).unwrap(),
            "[1e+16, 1e-07, 40.0, 0.42, \"ü\"]"
        );
    }
}
