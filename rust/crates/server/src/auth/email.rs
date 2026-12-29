//! Which e-mail addresses the profile form accepts: what Python's
//! `email.headerregistry.Address(addr_spec=...)` takes without a defect and
//! with both parts present. The rules follow `email._header_value_parser`;
//! one is stricter here: anything shaped like an encoded word is refused.

use std::iter::Peekable;
use std::str::Chars as Characters;

/// Whether the (already stripped) text is one address.
pub fn is_address(text: &str) -> bool {
    !text.contains(['\r', '\n']) && parse(&mut text.chars().peekable()).is_some()
}

type Chars<'a> = Peekable<Characters<'a>>;

/// Python reports only the ASCII controls and the space as not printable.
fn printable(c: char) -> bool {
    !matches!(c, '\0'..=' ' | '\u{7f}')
}

/// Python's `str.isspace`.
fn space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}

fn folding(c: char) -> bool {
    matches!(c, ' ' | '\t')
}

fn atext(c: char) -> bool {
    printable(c) && c != '\t' && !"()<>@,:;.\\\"[]".contains(c)
}

/// Folding white space takes all white space behind it along. `false` if
/// that included something outside ASCII.
fn fold(chars: &mut Chars<'_>) -> bool {
    let mut ascii = true;
    while let Some(c) = chars.next_if(|&c| space(c)) {
        ascii &= c.is_ascii();
    }
    ascii
}

/// The character a backslash stands before; nothing if white space follows,
/// which is then read as such.
fn quoted_pair(chars: &mut Chars<'_>) -> Option<char> {
    chars.next_if(|&c| !folding(c))
}

/// White space and comments.
fn cfws(chars: &mut Chars<'_>) -> Option<()> {
    let mut depth = 0usize;
    loop {
        match chars.peek() {
            Some(&c) if folding(c) => {
                fold(chars);
            }
            Some('(') => {
                chars.next();
                depth += 1;
            }
            Some(')') if depth > 0 => {
                chars.next();
                depth -= 1;
            }
            Some(_) if depth > 0 => {
                let c = chars.next()?;
                let c = if c == '\\' {
                    quoted_pair(chars)
                } else {
                    Some(c)
                };
                if c.is_some_and(|c| !printable(c)) {
                    return None;
                }
            }
            _ => return (depth == 0).then_some(()),
        }
    }
}

/// A quoted local part; it has to be ASCII and not empty.
fn quoted(chars: &mut Chars<'_>) -> Option<()> {
    chars.next();
    let mut empty = true;
    loop {
        let c = match chars.peek()? {
            '"' => {
                chars.next();
                return (!empty).then_some(());
            }
            &c if folding(c) => {
                if !fold(chars) {
                    return None;
                }
                empty = false;
                continue;
            }
            _ => chars.next()?,
        };
        if c == '=' && encoded_word(chars) {
            return None;
        }
        let c = if c == '\\' {
            quoted_pair(chars)
        } else {
            Some(c)
        };
        if let Some(c) = c {
            if !printable(c) || !c.is_ascii() {
                return None;
            }
            empty = false;
        }
    }
}

/// Whether the `=` just read starts something of the shape `=?...?=`.
fn encoded_word(chars: &Chars<'_>) -> bool {
    let mut rest = chars.clone();
    rest.next() == Some('?') && rest.collect::<String>().contains("?=")
}

/// Atoms joined by single dots. `false` if every character is white space.
fn dot_atom(chars: &mut Chars<'_>, allowed: fn(char) -> bool) -> Option<bool> {
    let mut start = chars.clone();
    if start.next() == Some('=') && encoded_word(&start) {
        return None;
    }
    let mut visible = false;
    loop {
        let mut empty = true;
        while let Some(c) = chars.next_if(|&c| allowed(c)) {
            empty = false;
            visible |= !space(c);
        }
        // Nothing between two dots, or at either end.
        if empty {
            return None;
        }
        if chars.next_if_eq(&'.').is_none() {
            return Some(visible);
        }
    }
}

/// `[...]`: one run of characters, white space only around it.
fn domain_literal(chars: &mut Chars<'_>) -> Option<()> {
    chars.next();
    if chars.peek().is_some_and(|&c| folding(c)) {
        fold(chars);
    }
    while let Some(c) = chars.next_if(|&c| !folding(c) && c != '[' && c != ']') {
        let c = if c == '\\' {
            // A quoted backslash is reported as obsolete.
            if chars.peek() == Some(&'\\') {
                return None;
            }
            quoted_pair(chars)
        } else {
            Some(c)
        };
        if c.is_some_and(|c| !printable(c)) {
            return None;
        }
    }
    if chars.peek().is_some_and(|&c| folding(c)) {
        fold(chars);
    }
    chars.next_if_eq(&']').map(|_| ())
}

fn parse(chars: &mut Chars<'_>) -> Option<()> {
    cfws(chars)?;
    if chars.peek() == Some(&'"') {
        quoted(chars)?;
    } else {
        dot_atom(chars, |c| atext(c) && c.is_ascii())?;
    }
    cfws(chars)?;
    chars.next_if_eq(&'@')?;
    cfws(chars)?;
    if chars.peek() == Some(&'[') {
        domain_literal(chars)?;
    } else if !dot_atom(chars, atext)? {
        return None;
    }
    cfws(chars)?;
    chars.peek().is_none().then_some(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn what_python_accepts() {
        for text in [
            "a@b",
            "\"a b\"@c",
            "a@[1.2.3.4]",
            "a(x)@b",
            "a @b",
            "a@ b",
            "a\t@b",
            "a@b(c)",
            "(c)a@b",
            "a@(c)b",
            "a@-",
            "first.last+tag@sub.example",
        ] {
            assert!(is_address(text), "{text:?}");
        }
    }

    #[test]
    fn what_python_refuses() {
        for text in [
            "",
            "a",
            "a@",
            "@b",
            "a b@c",
            "a@b c",
            "a..b@c",
            ".a@b",
            "a.@b",
            "a@b.",
            "ä@ö.de",
            "a@b,c",
            "<a@b>",
            "a@@b",
            "x y <a@b>",
            "\"\"@b",
            "a@[",
            "a@\"b\"",
            "a\u{1}@b",
            "a@b\u{1}",
            "a;@b",
            "a:b@c",
            "a@.b",
            "=?utf-8?q?x?=@b",
            "a@b..c",
            "\"a\"b@c",
            "a.\"b\"@c",
            "a\\b@c",
            "a@b]",
            "\u{7f}@b",
            "a\u{a0}@b",
        ] {
            assert!(!is_address(text), "{text:?}");
        }
    }
}
