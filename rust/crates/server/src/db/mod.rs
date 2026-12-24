//! One query layer over SQLite, MariaDB and PostgreSQL, on the schema the
//! Alembic migrations create. Nothing here creates or changes the schema.
//!
//! SQL is written with `?` placeholders. Timestamps travel as [`Micros`].

mod row;
mod url;

use std::fmt;
use std::time::Duration;

use jiff::civil;
use sqlx::mysql::{MySqlConnectOptions, MySqlPoolOptions};
use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{AssertSqlSafe, Executor, MySql, Pool, Postgres, Sqlite, Transaction};

use crate::time::Micros;
pub use row::Row;
pub use url::{Backend, DatabaseUrl};

/// The Alembic head this server was written against.
pub const SCHEMA_REVISION: &str = "0027";

const MYSQL_SESSION: &str = "SET SESSION sql_mode = 'STRICT_ALL_TABLES,NO_ZERO_IN_DATE,\
NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION,SIMULTANEOUS_ASSIGNMENT', \
time_zone = '+00:00', collation_connection = 'utf8mb4_nopad_bin'";

/// A failed statement. The text never carries values: database messages
/// quote keys, and keys include token hashes.
#[derive(Debug)]
pub struct DbError {
    kind: ErrorKind,
}

#[derive(Debug)]
enum ErrorKind {
    Sql {
        code: Option<String>,
        unique: bool,
        busy: bool,
    },
    Other(String),
}

impl DbError {
    pub fn other(message: impl Into<String>) -> Self {
        Self {
            kind: ErrorKind::Other(message.into()),
        }
    }

    pub fn is_unique_violation(&self) -> bool {
        matches!(self.kind, ErrorKind::Sql { unique: true, .. })
    }

    pub fn is_busy(&self) -> bool {
        matches!(self.kind, ErrorKind::Sql { busy: true, .. })
    }
}

impl fmt::Display for DbError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match &self.kind {
            ErrorKind::Sql { code, .. } => write!(
                f,
                "database error (code {})",
                code.as_deref().unwrap_or("unknown")
            ),
            ErrorKind::Other(message) => f.write_str(message),
        }
    }
}

impl std::error::Error for DbError {}

impl From<sqlx::Error> for DbError {
    fn from(error: sqlx::Error) -> Self {
        let kind = match &error {
            sqlx::Error::Database(database) => {
                let message = database.message().to_ascii_lowercase();
                ErrorKind::Sql {
                    code: database.code().map(|c| c.into_owned()),
                    unique: database.is_unique_violation(),
                    busy: message.contains("locked") || message.contains("busy"),
                }
            }
            sqlx::Error::ColumnDecode { index, .. } => {
                ErrorKind::Other(format!("database column {index} has an unexpected type"))
            }
            sqlx::Error::PoolTimedOut => ErrorKind::Other("database pool timed out".into()),
            sqlx::Error::Io(e) => ErrorKind::Other(format!("database I/O error: {}", e.kind())),
            _ => ErrorKind::Other("database driver error".into()),
        };
        Self { kind }
    }
}

pub type Result<T> = std::result::Result<T, DbError>;

/// A statement parameter. `None` is SQL `NULL` of that type.
#[derive(Debug, Clone)]
pub enum Arg {
    Int(Option<i64>),
    Float(Option<f64>),
    Text(Option<String>),
    Bytes(Option<Vec<u8>>),
    Bool(Option<bool>),
    Time(Option<Micros>),
    Date(Option<civil::Date>),
}

macro_rules! arg_from {
    ($($type:ty => $variant:ident($value:ident => $make:expr)),+ $(,)?) => {$(
        impl From<$type> for Arg {
            fn from($value: $type) -> Self {
                Arg::$variant($make)
            }
        }
    )+};
}

arg_from!(
    i64 => Int(v => Some(v)),
    Option<i64> => Int(v => v),
    f64 => Float(v => Some(v)),
    &str => Text(v => Some(v.to_owned())),
    &String => Text(v => Some(v.clone())),
    String => Text(v => Some(v)),
    Option<&str> => Text(v => v.map(str::to_owned)),
    Option<String> => Text(v => v),
    Vec<u8> => Bytes(v => Some(v)),
    bool => Bool(v => Some(v)),
    Micros => Time(v => Some(v)),
    Option<Micros> => Time(v => v),
    civil::Date => Date(v => Some(v)),
);

/// `args![a, b]` builds the parameter list of a statement.
macro_rules! args {
    ($($value:expr),* $(,)?) => {
        [$($crate::db::Arg::from($value)),*]
    };
}
pub(crate) use args;

#[derive(Clone)]
enum Pools {
    Sqlite(Pool<Sqlite>),
    Postgres(Pool<Postgres>),
    MySql(Pool<MySql>),
}

#[derive(Clone)]
pub struct Database {
    pools: Pools,
}

/// An open transaction; dropping it rolls back.
pub enum Tx {
    Sqlite(Transaction<'static, Sqlite>),
    Postgres(Transaction<'static, Postgres>),
    MySql(Transaction<'static, MySql>),
}

fn placeholders_for_postgres(sql: &str) -> String {
    let mut out = String::with_capacity(sql.len() + 16);
    let mut number = 0;
    for c in sql.chars() {
        if c == '?' {
            number += 1;
            out.push('$');
            out.push_str(&number.to_string());
        } else {
            out.push(c);
        }
    }
    out
}

fn chrono_time(value: Option<Micros>) -> Option<sqlx::types::chrono::NaiveDateTime> {
    value
        .and_then(|v| sqlx::types::chrono::DateTime::from_timestamp_micros(v.0))
        .map(|v| v.naive_utc())
}

fn chrono_date(value: Option<civil::Date>) -> Option<sqlx::types::chrono::NaiveDate> {
    value.and_then(|d| {
        sqlx::types::chrono::NaiveDate::from_ymd_opt(
            i32::from(d.year()),
            d.month().unsigned_abs().into(),
            d.day().unsigned_abs().into(),
        )
    })
}

macro_rules! run {
    ($sql:expr, $args:expr, $executor:expr, $method:ident, $time:expr, $date:expr) => {{
        let mut query = sqlx::query(AssertSqlSafe($sql));
        for arg in $args {
            query = match arg {
                Arg::Int(v) => query.bind(*v),
                Arg::Float(v) => query.bind(*v),
                Arg::Text(v) => query.bind(v.clone()),
                Arg::Bytes(v) => query.bind(v.clone()),
                Arg::Bool(v) => query.bind(*v),
                Arg::Time(v) => query.bind($time(*v)),
                Arg::Date(v) => query.bind($date(*v)),
            };
        }
        query.$method($executor).await
    }};
}

macro_rules! sqlite_run {
    ($sql:expr, $args:expr, $executor:expr, $method:ident) => {
        run!(
            $sql.to_owned(),
            $args,
            $executor,
            $method,
            |v: Option<Micros>| v.map(Micros::to_sql_text),
            |v: Option<civil::Date>| v.map(|d| d.to_string())
        )
    };
}
macro_rules! postgres_run {
    ($sql:expr, $args:expr, $executor:expr, $method:ident) => {
        run!(
            placeholders_for_postgres($sql),
            $args,
            $executor,
            $method,
            chrono_time,
            chrono_date
        )
    };
}
macro_rules! mysql_run {
    ($sql:expr, $args:expr, $executor:expr, $method:ident) => {
        run!(
            $sql.to_owned(),
            $args,
            $executor,
            $method,
            chrono_time,
            chrono_date
        )
    };
}

impl Database {
    /// Opens the pool and refuses a schema revision other than
    /// [`SCHEMA_REVISION`].
    pub async fn connect(url: &DatabaseUrl) -> Result<Self> {
        let database = Self {
            pools: match url.backend() {
                Backend::Sqlite => Pools::Sqlite(connect_sqlite(url).await?),
                Backend::Postgres => Pools::Postgres(connect_postgres(url).await?),
                Backend::MySql => Pools::MySql(connect_mysql(url).await?),
            },
        };
        database.check_revision().await?;
        Ok(database)
    }

    async fn check_revision(&self) -> Result<()> {
        let rows = self
            .fetch_all("SELECT version_num FROM alembic_version", &[])
            .await
            .map_err(|_| {
                DbError::other(
                    "cannot read the schema revision: the database has to be migrated \
                     by the Python service first",
                )
            })?;
        let revisions = rows
            .iter()
            .map(|row| row.text(0))
            .collect::<Result<Vec<_>>>()?;
        if revisions == [SCHEMA_REVISION] {
            Ok(())
        } else {
            let found: String = revisions
                .join(",")
                .chars()
                .filter(char::is_ascii_alphanumeric)
                .take(64)
                .collect();
            Err(DbError::other(format!(
                "unknown schema revision {found:?}, this server expects {SCHEMA_REVISION:?}"
            )))
        }
    }

    pub fn backend(&self) -> Backend {
        match self.pools {
            Pools::Sqlite(_) => Backend::Sqlite,
            Pools::Postgres(_) => Backend::Postgres,
            Pools::MySql(_) => Backend::MySql,
        }
    }

    /// A transaction for writing. SQLite takes the write lock at once, so a
    /// read followed by a write cannot fail half way with "database is
    /// locked".
    pub async fn begin(&self) -> Result<Tx> {
        Ok(match &self.pools {
            Pools::Sqlite(pool) => Tx::Sqlite(pool.begin_with("BEGIN IMMEDIATE").await?),
            Pools::Postgres(pool) => Tx::Postgres(pool.begin().await?),
            Pools::MySql(pool) => Tx::MySql(pool.begin().await?),
        })
    }

    pub async fn fetch_all(&self, sql: &str, args: &[Arg]) -> Result<Vec<Row>> {
        Ok(match &self.pools {
            Pools::Sqlite(pool) => sqlite_run!(sql, args, pool, fetch_all)?
                .into_iter()
                .map(Row::Sqlite)
                .collect(),
            Pools::Postgres(pool) => postgres_run!(sql, args, pool, fetch_all)?
                .into_iter()
                .map(Row::Postgres)
                .collect(),
            Pools::MySql(pool) => mysql_run!(sql, args, pool, fetch_all)?
                .into_iter()
                .map(Row::MySql)
                .collect(),
        })
    }

    pub async fn fetch_optional(&self, sql: &str, args: &[Arg]) -> Result<Option<Row>> {
        Ok(self.fetch_all(sql, args).await?.into_iter().next())
    }

    /// Runs one statement in its own write transaction and returns the number
    /// of matched rows.
    pub async fn execute(&self, sql: &str, args: &[Arg]) -> Result<u64> {
        let mut tx = self.begin().await?;
        let count = tx.execute(sql, args).await?;
        tx.commit().await?;
        Ok(count)
    }
}

impl Tx {
    pub fn backend(&self) -> Backend {
        match self {
            Tx::Sqlite(_) => Backend::Sqlite,
            Tx::Postgres(_) => Backend::Postgres,
            Tx::MySql(_) => Backend::MySql,
        }
    }

    /// ` FOR UPDATE` where the database has row locks.
    pub fn for_update(&self) -> &'static str {
        match self.backend() {
            Backend::Sqlite => "",
            Backend::Postgres | Backend::MySql => " FOR UPDATE",
        }
    }

    pub async fn fetch_all(&mut self, sql: &str, args: &[Arg]) -> Result<Vec<Row>> {
        Ok(match self {
            Tx::Sqlite(tx) => sqlite_run!(sql, args, &mut **tx, fetch_all)?
                .into_iter()
                .map(Row::Sqlite)
                .collect(),
            Tx::Postgres(tx) => postgres_run!(sql, args, &mut **tx, fetch_all)?
                .into_iter()
                .map(Row::Postgres)
                .collect(),
            Tx::MySql(tx) => mysql_run!(sql, args, &mut **tx, fetch_all)?
                .into_iter()
                .map(Row::MySql)
                .collect(),
        })
    }

    pub async fn fetch_optional(&mut self, sql: &str, args: &[Arg]) -> Result<Option<Row>> {
        Ok(self.fetch_all(sql, args).await?.into_iter().next())
    }

    pub async fn execute(&mut self, sql: &str, args: &[Arg]) -> Result<u64> {
        Ok(match self {
            Tx::Sqlite(tx) => sqlite_run!(sql, args, &mut **tx, execute)?.rows_affected(),
            Tx::Postgres(tx) => postgres_run!(sql, args, &mut **tx, execute)?.rows_affected(),
            Tx::MySql(tx) => mysql_run!(sql, args, &mut **tx, execute)?.rows_affected(),
        })
    }

    pub async fn commit(self) -> Result<()> {
        match self {
            Tx::Sqlite(tx) => tx.commit().await?,
            Tx::Postgres(tx) => tx.commit().await?,
            Tx::MySql(tx) => tx.commit().await?,
        }
        Ok(())
    }
}

async fn connect_sqlite(url: &DatabaseUrl) -> Result<Pool<Sqlite>> {
    // As Python's sqlite3: wait 30 s for a writer, no foreign key checks,
    // leave the journal mode alone.
    let options = SqliteConnectOptions::new()
        .filename(url.sqlite_path())
        .create_if_missing(false)
        .foreign_keys(false)
        .busy_timeout(Duration::from_secs(30));
    Ok(SqlitePoolOptions::new()
        .max_connections(8)
        .acquire_timeout(Duration::from_secs(60))
        .connect_with(options)
        .await?)
}

async fn connect_postgres(url: &DatabaseUrl) -> Result<Pool<Postgres>> {
    let options: PgConnectOptions = url.server_url().parse()?;
    Ok(PgPoolOptions::new()
        .max_connections(15)
        .test_before_acquire(true)
        .connect_with(options)
        .await?)
}

async fn connect_mysql(url: &DatabaseUrl) -> Result<Pool<MySql>> {
    let options: MySqlConnectOptions = url.server_url().parse()?;
    let options = options.charset("utf8mb4").collation("utf8mb4_nopad_bin");
    let pool = MySqlPoolOptions::new()
        .max_connections(15)
        .test_before_acquire(true)
        .max_lifetime(Duration::from_secs(3600))
        .after_connect(|connection, _| {
            Box::pin(async move {
                connection
                    .execute(sqlx::query(AssertSqlSafe(MYSQL_SESSION.to_owned())))
                    .await?;
                Ok(())
            })
        })
        .connect_with(options)
        .await?;
    let version: String = sqlx::query_scalar(AssertSqlSafe("SELECT VERSION()".to_owned()))
        .fetch_one(&pool)
        .await?;
    if !version.to_ascii_lowercase().contains("mariadb") {
        return Err(DbError::other(
            "the database server is MySQL, not MariaDB; only MariaDB is supported",
        ));
    }
    Ok(pool)
}
