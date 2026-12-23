//! Just enough JSON to read the recorded contracts without a dependency.
// Shared by several test targets; not every one uses every method.
#![allow(dead_code)]

#[derive(Debug, Clone, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Int(i64),
    Str(String),
    List(Vec<Json>),
    Map(Vec<(String, Json)>),
}

impl Json {
    pub fn get(&self, key: &str) -> &Json {
        match self {
            Json::Map(m) => m
                .iter()
                .find(|(k, _)| k == key)
                .map_or(&Json::Null, |e| &e.1),
            _ => &Json::Null,
        }
    }
    pub fn str(&self) -> &str {
        match self {
            Json::Str(s) => s,
            _ => "",
        }
    }
    pub fn int(&self) -> i64 {
        match self {
            Json::Int(n) => *n,
            _ => 0,
        }
    }
    pub fn flag(&self) -> bool {
        *self == Json::Bool(true)
    }
    pub fn list(&self) -> &[Json] {
        match self {
            Json::List(l) => l,
            _ => &[],
        }
    }
    pub fn strings(&self) -> Vec<String> {
        self.list().iter().map(|v| v.str().to_owned()).collect()
    }
}

pub fn fixture(name: &str) -> Vec<Json> {
    let path = format!(
        "{}/../../fixtures/watchdog/{name}.json",
        env!("CARGO_MANIFEST_DIR")
    );
    let text = std::fs::read_to_string(path).expect("fixture");
    let mut chars = text.chars().peekable();
    let cases = value(&mut chars).get("cases").list().to_vec();
    assert!(!cases.is_empty());
    cases
}

type Chars<'a> = std::iter::Peekable<std::str::Chars<'a>>;

fn next(c: &mut Chars) -> char {
    while c.peek().is_some_and(|c| c.is_whitespace()) {
        c.next();
    }
    c.next().expect("unexpected end of JSON")
}

fn value(c: &mut Chars) -> Json {
    match next(c) {
        '"' => Json::Str(string(c)),
        open @ ('[' | '{') => {
            let close = if open == '[' { ']' } else { '}' };
            let (mut list, mut map) = (Vec::new(), Vec::new());
            loop {
                while c.peek().is_some_and(|c| c.is_whitespace() || *c == ',') {
                    c.next();
                }
                if c.peek() == Some(&close) {
                    c.next();
                    break;
                }
                if open == '[' {
                    list.push(value(c));
                } else {
                    assert_eq!(next(c), '"');
                    let key = string(c);
                    assert_eq!(next(c), ':');
                    map.push((key, value(c)));
                }
            }
            if open == '[' {
                Json::List(list)
            } else {
                Json::Map(map)
            }
        }
        first => {
            let mut word = first.to_string();
            while c.peek().is_some_and(|c| c.is_ascii_alphanumeric()) {
                word.extend(c.next());
            }
            match word.as_str() {
                "null" => Json::Null,
                "true" => Json::Bool(true),
                "false" => Json::Bool(false),
                n => Json::Int(n.parse().expect("integer")),
            }
        }
    }
}

fn string(c: &mut Chars) -> String {
    let mut out = String::new();
    loop {
        match c.next().expect("unterminated string") {
            '"' => return out,
            '\\' => match c.next().expect("escape") {
                'n' => out.push('\n'),
                't' => out.push('\t'),
                'r' => out.push('\r'),
                'u' => {
                    let hex: String = (0..4).filter_map(|_| c.next()).collect();
                    let code = u32::from_str_radix(&hex, 16).expect("hex");
                    out.push(char::from_u32(code).expect("scalar value"));
                }
                other => out.push(other),
            },
            other => out.push(other),
        }
    }
}
