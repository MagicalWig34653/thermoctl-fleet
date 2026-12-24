//! `FLEET_DATABASE_URL` in the form the Python service takes it
//! (SQLAlchemy: `dialect+driver://`).

use std::fmt;
use std::path::PathBuf;

use super::{DbError, Result};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Backend {
    Sqlite,
    Postgres,
    MySql,
}

/// Holds a password, so `Debug` shows the backend only.
#[derive(Clone)]
pub struct DatabaseUrl {
    backend: Backend,
    rest: String,
}

impl fmt::Debug for DatabaseUrl {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "DatabaseUrl({:?})", self.backend)
    }
}

impl DatabaseUrl {
    pub fn parse(url: &str) -> Result<Self> {
        let unsupported = || DbError::other("unsupported database URL");
        let (scheme, rest) = url.split_once("://").ok_or_else(unsupported)?;
        let dialect = scheme.split('+').next().unwrap_or_default();
        let backend = match dialect {
            "sqlite" => Backend::Sqlite,
            "postgresql" | "postgres" => Backend::Postgres,
            "mysql" | "mariadb" => Backend::MySql,
            _ => return Err(unsupported()),
        };
        // `sqlite:///relative` and `sqlite:////absolute`; no in-memory database.
        if backend == Backend::Sqlite && rest.strip_prefix('/').is_none_or(str::is_empty) {
            return Err(unsupported());
        }
        Ok(Self {
            backend,
            rest: rest.to_owned(),
        })
    }

    pub fn backend(&self) -> Backend {
        self.backend
    }

    pub(super) fn sqlite_path(&self) -> PathBuf {
        let path = self.rest.strip_prefix('/').unwrap_or(&self.rest);
        PathBuf::from(path.split('?').next().unwrap_or(path))
    }

    /// The URL for the sqlx driver: no driver suffix, no `charset`, and
    /// PyMySQL's `ssl_ca` under its sqlx name.
    pub fn server_url(&self) -> String {
        let scheme = match self.backend {
            Backend::Postgres => "postgres",
            _ => "mysql",
        };
        let (base, query) = match self.rest.split_once('?') {
            Some((base, query)) => (base, query),
            None => (self.rest.as_str(), ""),
        };
        let parameters: Vec<String> = query
            .split('&')
            .filter(|p| !p.is_empty() && !p.starts_with("charset="))
            .map(|p| p.replacen("ssl_ca=", "ssl-ca=", 1))
            .collect();
        if parameters.is_empty() {
            format!("{scheme}://{base}")
        } else {
            format!("{scheme}://{base}?{}", parameters.join("&"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_urls_are_understood() {
        let url =
            DatabaseUrl::parse("mysql+pymysql://u:p%40@h:3306/fleet?charset=utf8mb4").unwrap();
        assert_eq!(url.backend(), Backend::MySql);
        assert_eq!(url.server_url(), "mysql://u:p%40@h:3306/fleet");
        let url = DatabaseUrl::parse("postgresql+psycopg://u@h/fleet?sslmode=require").unwrap();
        assert_eq!(url.server_url(), "postgres://u@h/fleet?sslmode=require");
        let url = DatabaseUrl::parse("sqlite:////var/lib/fleet/fleet.db").unwrap();
        assert_eq!(url.sqlite_path(), PathBuf::from("/var/lib/fleet/fleet.db"));
        let url = DatabaseUrl::parse("sqlite:///fleet.db").unwrap();
        assert_eq!(url.sqlite_path(), PathBuf::from("fleet.db"));
    }

    #[test]
    fn errors_and_debug_do_not_carry_the_password() {
        let url = DatabaseUrl::parse("postgresql://u:hunter2@h/fleet").unwrap();
        assert_eq!(format!("{url:?}"), "DatabaseUrl(Postgres)");
        let error = DatabaseUrl::parse("oracle://u:hunter2@h/x").unwrap_err();
        assert!(!error.to_string().contains("hunter2"));
        assert!(DatabaseUrl::parse("sqlite://").is_err());
    }
}
