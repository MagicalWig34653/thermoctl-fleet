use std::collections::HashMap;

use super::Store;
use crate::db::{Result, args};
use crate::time::Micros;

pub struct Apartment {
    pub label: String,
    pub property_id: Option<i64>,
    pub state: String,
    pub pilot_mode: bool,
}

pub struct Assignment {
    pub device_id: String,
    pub started_at: Micros,
}

impl Store {
    async fn text_of(&self, sql: &str, key: &str) -> Result<Option<String>> {
        match self.database().fetch_optional(sql, &args![key]).await? {
            Some(row) => row.opt_text(0),
            None => Ok(None),
        }
    }

    pub async fn apartment_token_hash(&self, apartment: &str) -> Result<Option<String>> {
        self.text_of("SELECT token_hash FROM apartments WHERE id = ?", apartment)
            .await
    }

    pub async fn apartment_old_token_hash(&self, apartment: &str) -> Result<Option<String>> {
        self.text_of(
            "SELECT reauth_old_token_hash FROM apartments WHERE id = ?",
            apartment,
        )
        .await
    }

    pub async fn apartment_by_token_hash(&self, hash: &str) -> Result<Option<String>> {
        self.text_of("SELECT id FROM apartments WHERE token_hash = ?", hash)
            .await
    }

    pub async fn apartment_by_old_token_hash(&self, hash: &str) -> Result<Option<String>> {
        self.text_of(
            "SELECT id FROM apartments WHERE reauth_old_token_hash = ?",
            hash,
        )
        .await
    }

    pub async fn apartment(&self, apartment: &str) -> Result<Option<Apartment>> {
        let row = self
            .database()
            .fetch_optional(
                "SELECT label, property_id, state, pilot_mode FROM apartments WHERE id = ?",
                &args![apartment],
            )
            .await?;
        row.map(|row| {
            Ok(Apartment {
                label: row.text(0)?,
                property_id: row.opt_int(1)?,
                state: row.text(2)?,
                pilot_mode: row.boolean(3)?,
            })
        })
        .transpose()
    }

    /// The apartment's name for people: `"Property · Label"`, else the label,
    /// else the id.
    pub async fn apartment_place(&self, id: &str) -> Result<String> {
        let Some(apartment) = self.apartment(id).await? else {
            return Ok(id.to_owned());
        };
        let property = match apartment.property_id {
            Some(property) => self
                .database()
                .fetch_optional("SELECT name FROM properties WHERE id = ?", &args![property])
                .await?
                .map(|row| row.text(0))
                .transpose()?,
            None => None,
        };
        let name = if apartment.label.is_empty() {
            id
        } else {
            &apartment.label
        };
        Ok(match property {
            Some(property) if !property.is_empty() && !apartment.label.is_empty() => {
                format!("{property} · {name}")
            }
            _ => name.to_owned(),
        })
    }

    pub async fn apartment_ids(&self) -> Result<Vec<String>> {
        self.database()
            .fetch_all("SELECT id FROM apartments", &[])
            .await?
            .iter()
            .map(|row| row.text(0))
            .collect()
    }

    /// Apartments out of operation (`"retired"` or `"no_device"`): they raise
    /// no alarm.
    pub async fn inactive_apartments(&self) -> Result<HashMap<String, &'static str>> {
        let rows = self
            .database()
            .fetch_all(
                "SELECT id, state FROM apartments WHERE state = 'retired' OR NOT EXISTS \
                 (SELECT 1 FROM assignments WHERE assignments.apartment_id = apartments.id \
                 AND assignments.ended_at IS NULL)",
                &[],
            )
            .await?;
        rows.iter()
            .map(|row| {
                let why = if row.text(1)? == "retired" {
                    "retired"
                } else {
                    "no_device"
                };
                Ok((row.text(0)?, why))
            })
            .collect()
    }

    pub async fn current_assignment(&self, apartment: &str) -> Result<Option<Assignment>> {
        let row = self
            .database()
            .fetch_optional(
                "SELECT device_id, started_at FROM assignments WHERE apartment_id = ? \
                 AND ended_at IS NULL",
                &args![apartment],
            )
            .await?;
        row.map(|row| {
            Ok(Assignment {
                device_id: row.text(0)?,
                started_at: row.time(1)?,
            })
        })
        .transpose()
    }

    /// The assigned device, if it is also in the inventory.
    pub async fn current_device(&self, apartment: &str) -> Result<Option<String>> {
        let Some(assignment) = self.current_assignment(apartment).await? else {
            return Ok(None);
        };
        self.text_of("SELECT id FROM devices WHERE id = ?", &assignment.device_id)
            .await
    }
}
