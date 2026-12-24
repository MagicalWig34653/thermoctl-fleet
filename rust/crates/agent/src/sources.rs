//! The allowed image sources (port of `agent/sources.py`, specification
//! section 13). The cloud names version and digest, never the source.

use crate::pytext;

pub const ALLOWED_SOURCES: [(&str, &str); 4] = [
    ("thermoctl", "ghcr.io/magicalwig34653/thermoctl"),
    ("agent", "ghcr.io/magicalwig34653/thermoctl-agent"),
    ("zigbee2mqtt", "docker.io/koenkk/zigbee2mqtt"),
    ("mosquitto", "docker.io/library/eclipse-mosquitto"),
];

pub fn allowed_source(service: &str) -> Option<&'static str> {
    ALLOWED_SOURCES
        .iter()
        .find(|(name, _)| *name == service)
        .map(|(_, source)| *source)
}

fn alphanumeric(c: char) -> bool {
    c.is_ascii_lowercase() || c.is_ascii_digit()
}

/// `[a-z0-9]+(?:-[a-z0-9]+)*`
fn is_domain_component(text: &str) -> bool {
    text.split('-')
        .all(|part| !part.is_empty() && part.chars().all(alphanumeric))
}

/// `[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*`
fn is_path_component(text: &str) -> bool {
    let (Some(first), Some(last)) = (text.chars().next(), text.chars().next_back()) else {
        return false;
    };
    alphanumeric(first)
        && alphanumeric(last)
        && text.split(alphanumeric).all(|separator| {
            matches!(separator, "" | "." | "_" | "__") || separator.chars().all(|c| c == '-')
        })
}

/// The canonical `registry/path`, or `None` if `image` is not certainly one:
/// no tag, digest, port, user, upper case or empty component.
pub fn normalize_repository(image: &str) -> Option<String> {
    if image.is_empty()
        || image
            .chars()
            .any(|c| pytext::is_space(c) || c.is_uppercase() || c == '@' || c == ':')
        || image.starts_with('/')
        || image.ends_with('/')
        || image.contains("//")
    {
        return None;
    }
    let mut path: Vec<&str> = image.split('/').collect();
    let looks_like_domain = path.len() > 1 && (path[0].contains('.') || path[0] == "localhost");
    let mut domain = "docker.io";
    if looks_like_domain {
        domain = path.remove(0);
        if !domain.split('.').all(is_domain_component) {
            return None;
        }
    }
    if domain == "index.docker.io" {
        domain = "docker.io";
    }
    if domain == "docker.io" && path.len() == 1 {
        path.insert(0, "library");
    }
    path.iter()
        .all(|part| is_path_component(part))
        .then(|| format!("{domain}/{}", path.join("/")))
}

/// Exact equality of the normalized repository, never a prefix.
pub fn image_repo_matches_source(service: &str, image: &str) -> bool {
    allowed_source(service)
        .is_some_and(|allowed| normalize_repository(image).as_deref() == Some(allowed))
}

/// `^sha256:[0-9a-f]{64}$`
pub fn digest_is_well_formed(digest: &str) -> bool {
    digest.strip_prefix("sha256:").is_some_and(|hex| {
        hex.len() == 64 && hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    })
}
