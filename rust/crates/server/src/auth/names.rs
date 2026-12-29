//! `str.strip()` and `fleet.ui_auth.normalize_username`: two names that
//! differ only in case or compatibility forms are one account.

use icu_casemap::CaseMapper;
use unicode_normalization::UnicodeNormalization;

/// Python's `str.strip()`: the information separators count as space there.
pub fn strip(value: &str) -> &str {
    value.trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
}

/// NFKC, then full case folding.
pub fn normalize_username(username: &str) -> String {
    let composed: String = username.nfkc().collect();
    CaseMapper::new().fold_string(&composed).into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn case_and_compatibility_forms_are_one_name() {
        for (typed, stored) in [
            ("Anna", "anna"),
            ("ANNA", "anna"),
            ("Ａｎｎａ", "anna"),
            ("Straße", "strasse"),
            ("ﬁx", "fix"),
            ("İ", "i\u{307}"),
            ("ς", "σ"),
        ] {
            assert_eq!(normalize_username(typed), stored, "{typed}");
        }
    }

    #[test]
    fn strip_takes_what_python_takes() {
        assert_eq!(strip("\u{1c}\u{3000} a b \t\u{1f}"), "a b");
        assert_eq!(strip("\u{200b}a"), "\u{200b}a");
    }
}
