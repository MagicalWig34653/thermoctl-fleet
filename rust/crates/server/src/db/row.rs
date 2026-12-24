use jiff::civil;
use sqlx::Row as _;
use sqlx::mysql::MySqlRow;
use sqlx::postgres::PgRow;
use sqlx::sqlite::SqliteRow;
use sqlx::types::chrono::{NaiveDate, NaiveDateTime};

use super::{DbError, Result};
use crate::time::Micros;

/// One result row, read by column position. Every getter has an `opt_` form
/// for nullable columns; the plain form treats `NULL` as an error.
pub enum Row {
    Sqlite(SqliteRow),
    Postgres(PgRow),
    MySql(MySqlRow),
}

fn required<T>(value: Option<T>, index: usize) -> Result<T> {
    value.ok_or_else(|| DbError::other(format!("database column {index} is unexpectedly NULL")))
}

fn unexpected(index: usize) -> DbError {
    DbError::other(format!("database column {index} holds an unexpected value"))
}

impl Row {
    pub fn opt_int(&self, index: usize) -> Result<Option<i64>> {
        Ok(match self {
            Row::Sqlite(row) => row.try_get_unchecked(index)?,
            Row::MySql(row) => row.try_get_unchecked(index)?,
            Row::Postgres(row) => match row.try_get::<Option<i32>, _>(index) {
                Ok(value) => value.map(i64::from),
                Err(_) => match row.try_get::<Option<i64>, _>(index) {
                    Ok(value) => value,
                    Err(_) => row.try_get::<Option<i16>, _>(index)?.map(i64::from),
                },
            },
        })
    }

    pub fn int(&self, index: usize) -> Result<i64> {
        required(self.opt_int(index)?, index)
    }

    pub fn opt_float(&self, index: usize) -> Result<Option<f64>> {
        Ok(match self {
            Row::Sqlite(row) => row.try_get_unchecked(index)?,
            Row::MySql(row) => row.try_get_unchecked(index)?,
            Row::Postgres(row) => row.try_get(index)?,
        })
    }

    pub fn opt_text(&self, index: usize) -> Result<Option<String>> {
        // Unchecked: MariaDB reports a `_bin` collation like a binary column.
        Ok(match self {
            Row::Sqlite(row) => row.try_get_unchecked(index)?,
            Row::MySql(row) => row.try_get_unchecked(index)?,
            Row::Postgres(row) => row.try_get(index)?,
        })
    }

    pub fn text(&self, index: usize) -> Result<String> {
        required(self.opt_text(index)?, index)
    }

    pub fn opt_bytes(&self, index: usize) -> Result<Option<Vec<u8>>> {
        Ok(match self {
            Row::Sqlite(row) => row.try_get_unchecked(index)?,
            Row::MySql(row) => row.try_get_unchecked(index)?,
            Row::Postgres(row) => row.try_get(index)?,
        })
    }

    pub fn bytes(&self, index: usize) -> Result<Vec<u8>> {
        required(self.opt_bytes(index)?, index)
    }

    pub fn opt_boolean(&self, index: usize) -> Result<Option<bool>> {
        Ok(match self {
            Row::Sqlite(row) => row
                .try_get_unchecked::<Option<i64>, _>(index)?
                .map(|v| v != 0),
            Row::MySql(row) => row
                .try_get_unchecked::<Option<i8>, _>(index)?
                .map(|v| v != 0),
            Row::Postgres(row) => row.try_get(index)?,
        })
    }

    pub fn boolean(&self, index: usize) -> Result<bool> {
        required(self.opt_boolean(index)?, index)
    }

    pub fn opt_time(&self, index: usize) -> Result<Option<Micros>> {
        let value: Option<NaiveDateTime> = match self {
            Row::Sqlite(row) => {
                let text: Option<String> = row.try_get_unchecked(index)?;
                return match text {
                    None => Ok(None),
                    Some(text) => Micros::from_sql_text(&text)
                        .map(Some)
                        .ok_or_else(|| unexpected(index)),
                };
            }
            Row::MySql(row) => row.try_get_unchecked(index)?,
            Row::Postgres(row) => row.try_get(index)?,
        };
        Ok(value.map(|v| Micros(v.and_utc().timestamp_micros())))
    }

    pub fn time(&self, index: usize) -> Result<Micros> {
        required(self.opt_time(index)?, index)
    }

    pub fn date(&self, index: usize) -> Result<civil::Date> {
        let value: NaiveDate = match self {
            Row::Sqlite(row) => {
                let text: String = row.try_get_unchecked(index)?;
                return text.parse().map_err(|_| unexpected(index));
            }
            Row::MySql(row) => row.try_get_unchecked(index)?,
            Row::Postgres(row) => row.try_get(index)?,
        };
        // `chrono`'s text form of a date is the ISO one `jiff` parses.
        value.to_string().parse().map_err(|_| unexpected(index))
    }
}
