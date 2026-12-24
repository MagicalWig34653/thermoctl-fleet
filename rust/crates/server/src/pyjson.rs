//! JSON text as Python's `json.dumps` writes it, for columns both servers
//! read and write.

use std::fmt::Write as _;

pub enum Json {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    Array(Vec<Json>),
    /// Keys in insertion order.
    Object(Vec<(&'static str, Json)>),
}

impl From<&str> for Json {
    fn from(value: &str) -> Self {
        Json::Str(value.to_owned())
    }
}

fn string(out: &mut String, value: &str, ensure_ascii: bool) {
    out.push('"');
    for c in value.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if c < ' ' || (ensure_ascii && c >= '\u{7f}') => {
                let mut units = [0; 2];
                for unit in c.encode_utf16(&mut units) {
                    // Writing to a String cannot fail.
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn write(out: &mut String, value: &Json, ensure_ascii: bool) {
    match value {
        Json::Null => out.push_str("null"),
        Json::Bool(v) => out.push_str(if *v { "true" } else { "false" }),
        Json::Int(v) => out.push_str(&v.to_string()),
        Json::Float(v) => out.push_str(&serde_json::Value::from(*v).to_string()),
        Json::Str(v) => string(out, v, ensure_ascii),
        Json::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push_str(", ");
                }
                write(out, item, ensure_ascii);
            }
            out.push(']');
        }
        Json::Object(entries) => {
            out.push('{');
            for (index, (key, item)) in entries.iter().enumerate() {
                if index > 0 {
                    out.push_str(", ");
                }
                string(out, key, ensure_ascii);
                out.push_str(": ");
                write(out, item, ensure_ascii);
            }
            out.push('}');
        }
    }
}

pub fn dumps(value: &Json) -> String {
    let mut out = String::new();
    write(&mut out, value, true);
    out
}

/// `ensure_ascii=False`.
pub fn dumps_unicode(value: &Json) -> String {
    let mut out = String::new();
    write(&mut out, value, false);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_python_separators_and_escapes() {
        let value = Json::Object(vec![
            ("a", Json::Null),
            ("b", Json::Array(vec![Json::Int(1), "ü\u{7f}\n".into()])),
        ]);
        assert_eq!(dumps(&value), r#"{"a": null, "b": [1, "\u00fc\u007f\n"]}"#);
        assert_eq!(
            dumps_unicode(&value),
            "{\"a\": null, \"b\": [1, \"ü\u{7f}\\n\"]}"
        );
    }
}
