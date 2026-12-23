//! manifest.json, written by `agent/restore.py`, read with the rules of Go's encoding/json:
//! keys match case-insensitively, `null` changes nothing, a repeated key decodes again into
//! what is already there.

use crate::staging::StagingRoot;
use crate::{Error, detail};
use serde::de::{Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};

/// The closed set of files this program ever moves.
const ALLOWED_PATHS: [&str; 3] = [
    "thermoctl.db",
    "zigbee2mqtt/database.db",
    "zigbee2mqtt/coordinator_backup.json",
];

#[derive(Default)]
pub struct Manifest {
    pub backup_id: String,
    pub files: Vec<ManifestFile>,
}

#[derive(Default, Clone)]
pub struct ManifestFile {
    /// Relative to the staging directory, "/"-separated.
    pub path: String,
    pub size_bytes: i64,
    pub sha256: String,
}

/// A JSON value that keeps the order of keys and every repetition.
pub enum Json {
    Null,
    Int(i64),
    /// Booleans and numbers that are not an int64: never valid for a known field.
    Other,
    Str(String),
    Array(Vec<Json>),
    Object(Vec<(String, Json)>),
}

struct JsonVisitor;

impl<'de> Visitor<'de> for JsonVisitor {
    type Value = Json;
    fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        f.write_str("a JSON value")
    }
    fn visit_unit<E>(self) -> Result<Json, E> {
        Ok(Json::Null)
    }
    fn visit_bool<E>(self, _: bool) -> Result<Json, E> {
        Ok(Json::Other)
    }
    fn visit_i64<E>(self, n: i64) -> Result<Json, E> {
        Ok(Json::Int(n))
    }
    fn visit_u64<E>(self, n: u64) -> Result<Json, E> {
        Ok(i64::try_from(n).map_or(Json::Other, Json::Int))
    }
    fn visit_f64<E>(self, _: f64) -> Result<Json, E> {
        Ok(Json::Other)
    }
    fn visit_str<E>(self, s: &str) -> Result<Json, E> {
        Ok(Json::Str(s.to_owned()))
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Json, A::Error> {
        let mut out = Vec::new();
        while let Some(value) = seq.next_element()? {
            out.push(value);
        }
        Ok(Json::Array(out))
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Json, A::Error> {
        let mut out = Vec::new();
        while let Some(entry) = map.next_entry()? {
            out.push(entry);
        }
        Ok(Json::Object(out))
    }
}

impl<'de> Deserialize<'de> for Json {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Json, D::Error> {
        d.deserialize_any(JsonVisitor)
    }
}

/// Go decodes every invalid byte to one U+FFFD.
pub fn utf8_like_go(bytes: &[u8]) -> String {
    let mut out = String::new();
    for chunk in bytes.utf8_chunks() {
        out.push_str(chunk.valid());
        out.extend(chunk.invalid().iter().map(|_| '\u{fffd}'));
    }
    out
}

pub fn parse_json(data: &[u8]) -> Option<Json> {
    serde_json::from_str(&utf8_like_go(data)).ok()
}

/// Calls `field` for every member of an object, keys folded as Go folds them. `null` is an
/// empty object.
pub fn object(value: Json, mut field: impl FnMut(&str, Json) -> Option<()>) -> Option<()> {
    match value {
        Json::Null => Some(()),
        Json::Object(members) => members.into_iter().try_for_each(|(key, value)| {
            let fold = |c: char| match c {
                '\u{17f}' => 's',
                '\u{212a}' => 'k',
                c => c.to_ascii_lowercase(),
            };
            field(&key.chars().map(fold).collect::<String>(), value)
        }),
        _ => None,
    }
}

pub fn string(into: &mut String, value: Json) -> Option<()> {
    match value {
        Json::Null => {}
        Json::Str(s) => *into = s,
        _ => return None,
    }
    Some(())
}

/// Go's decoding into a slice field: elements of an earlier array are reused.
pub struct Slice<T> {
    backing: Vec<T>,
    len: usize,
}

impl<T: Default + Clone> Slice<T> {
    pub fn new() -> Self {
        Slice {
            backing: Vec::new(),
            len: 0,
        }
    }
    pub fn decode(
        &mut self,
        value: Json,
        element: impl Fn(&mut T, Json) -> Option<()>,
    ) -> Option<()> {
        let items = match value {
            Json::Null => Vec::new(),
            Json::Array(items) => items,
            _ => return None,
        };
        self.len = items.len();
        if items.is_empty() {
            self.backing.clear();
        }
        for (i, item) in items.into_iter().enumerate() {
            if i == self.backing.len() {
                self.backing.push(T::default());
            }
            element(&mut self.backing[i], item)?;
        }
        Some(())
    }
    pub fn into_vec(mut self) -> Vec<T> {
        self.backing.truncate(self.len);
        self.backing
    }
}

/// None for anything Go's json.Unmarshal reports as an error.
pub fn decode_manifest(data: &[u8]) -> Option<Manifest> {
    let mut manifest = Manifest::default();
    let mut files = Slice::<ManifestFile>::new();
    // Not used, but a non-string is an error.
    let mut staged_at = String::new();
    object(parse_json(data)?, |key, value| match key {
        "backup_id" => string(&mut manifest.backup_id, value),
        "staged_at" => string(&mut staged_at, value),
        "files" => files.decode(value, |file, value| {
            object(value, |key, value| match key {
                "path" => string(&mut file.path, value),
                "sha256" => string(&mut file.sha256, value),
                "size_bytes" => match value {
                    Json::Null => Some(()),
                    Json::Int(n) => {
                        file.size_bytes = n;
                        Some(())
                    }
                    _ => None,
                },
                _ => Some(()),
            })
        }),
        _ => Some(()),
    })?;
    manifest.files = files.into_vec();
    Some(manifest)
}

/// The manifest and its raw bytes, read once; None if there is none.
pub fn parse_manifest(sr: &mut StagingRoot) -> Result<Option<(Manifest, Vec<u8>)>, Error> {
    let Some(data) = sr.read_manifest_bytes()? else {
        return Ok(None);
    };
    let manifest = decode_manifest(&data).ok_or(Error::Unsafe(detail::MANIFEST_MALFORMED))?;
    Ok(Some((manifest, data)))
}

/// Relative, in clean form, without "..".
pub fn is_safe_manifest_path(path: &str) -> bool {
    path.split('/').all(|part| !matches!(part, "" | "." | ".."))
}

pub fn validate_manifest_shape(manifest: &Manifest) -> Result<(), Error> {
    let malformed = Err(Error::Unsafe(detail::MANIFEST_MALFORMED));
    if manifest.backup_id.is_empty() || manifest.files.is_empty() {
        return malformed;
    }
    for (i, file) in manifest.files.iter().enumerate() {
        if manifest.files[..i].iter().any(|f| f.path == file.path) {
            return malformed;
        }
        if !is_safe_manifest_path(&file.path) {
            return Err(Error::Unsafe(detail::UNSAFE_PATH));
        }
        if !ALLOWED_PATHS.contains(&file.path.as_str()) {
            return Err(Error::Unsafe(detail::UNKNOWN_FILE_NAME));
        }
        if file.size_bytes < 0 || file.sha256.is_empty() {
            return malformed;
        }
    }
    Ok(())
}
