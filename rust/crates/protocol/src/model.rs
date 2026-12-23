use std::fmt;

/// A rule of the contract was broken. The message names the field, never the
/// value, so that it can be logged.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidationError(pub(crate) String);

impl fmt::Display for ValidationError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for ValidationError {}

/// The limits and cross-field rules of a model, including its nested models.
pub trait Validate {
    fn validate(&self) -> Result<(), ValidationError> {
        Ok(())
    }
}

pub(crate) fn ensure(ok: bool, message: &str) -> Result<(), ValidationError> {
    if ok {
        Ok(())
    } else {
        Err(ValidationError(message.to_owned()))
    }
}

/// Length in characters, as Python counts it.
pub(crate) fn length(
    field: &str,
    value: &str,
    min: usize,
    max: usize,
) -> Result<(), ValidationError> {
    let count = value.chars().count();
    ensure(
        (min..=max).contains(&count),
        &format!("{field}: length out of range"),
    )
}

pub(crate) fn non_empty(field: &str, value: &str) -> Result<(), ValidationError> {
    length(field, value, 1, usize::MAX)
}

pub(crate) fn range<T: PartialOrd>(
    field: &str,
    value: T,
    min: T,
    max: T,
) -> Result<(), ValidationError> {
    ensure(
        value >= min && value <= max,
        &format!("{field}: out of range"),
    )
}

pub(crate) fn lower_hex(value: &str, digits: usize) -> bool {
    value.len() == digits
        && value
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Wires serde to a struct deriving with `#[serde(remote = "Self")]`: input
/// must be an object (the last duplicate key wins, as in Python) and pass
/// `Validate`, also on the way out.
macro_rules! model {
    ($($type:ident),+ $(,)?) => {$(
        impl<'de> serde::Deserialize<'de> for $type {
            fn deserialize<D: serde::Deserializer<'de>>(source: D) -> Result<Self, D::Error> {
                use serde::de::Error;
                // serde's own messages quote the input, which may be a secret.
                let invalid = concat!("invalid ", stringify!($type));
                let map = serde_json::Map::<String, serde_json::Value>::deserialize(source)
                    .map_err(|_| D::Error::custom(invalid))?;
                let model = $type::deserialize(serde_json::Value::Object(map))
                    .map_err(|_| D::Error::custom(invalid))?;
                $crate::Validate::validate(&model).map_err(D::Error::custom)?;
                Ok(model)
            }
        }

        impl serde::Serialize for $type {
            fn serialize<S: serde::Serializer>(&self, target: S) -> Result<S::Ok, S::Error> {
                use serde::ser::Error;
                $crate::Validate::validate(self).map_err(S::Error::custom)?;
                $type::serialize(self, target)
            }
        }
    )+};
}

/// `Debug` with the listed fields only, for structs holding secrets or content
/// that must not reach a log.
macro_rules! redacted_debug {
    ($type:ident { $($field:ident),* $(,)? }) => {
        impl std::fmt::Debug for $type {
            fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                formatter
                    .debug_struct(stringify!($type))
                    $(.field(stringify!($field), &self.$field))*
                    .finish_non_exhaustive()
            }
        }
    };
}

/// A closed string enum. Only the exact string is accepted.
macro_rules! str_enum {
    ($(#[$meta:meta])* $name:ident { $($(#[$variant_meta:meta])* $variant:ident = $text:literal),+ $(,)? }) => {
        $(#[$meta])*
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
        pub enum $name {
            $($(#[$variant_meta])* $variant),+
        }

        impl $name {
            pub const ALL: &'static [$name] = &[$($name::$variant),+];

            pub fn as_str(self) -> &'static str {
                match self {
                    $($name::$variant => $text),+
                }
            }
        }

        impl serde::Serialize for $name {
            fn serialize<S: serde::Serializer>(&self, target: S) -> Result<S::Ok, S::Error> {
                target.serialize_str(self.as_str())
            }
        }

        impl<'de> serde::Deserialize<'de> for $name {
            fn deserialize<D: serde::Deserializer<'de>>(source: D) -> Result<Self, D::Error> {
                let text = String::deserialize(source)?;
                Self::ALL
                    .iter()
                    .copied()
                    .find(|value| value.as_str() == text)
                    .ok_or_else(|| {
                        serde::de::Error::custom(concat!("not a ", stringify!($name)))
                    })
            }
        }
    };
}
