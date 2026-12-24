use super::Store;
use crate::db::{Backend, Result, Row, args};
use crate::time::Micros;

#[derive(Debug, Clone)]
pub struct AlarmRow {
    pub id: i64,
    pub apartment_id: String,
    pub kind: String,
    pub urgency: String,
    pub raised_at: Micros,
    pub cleared_at: Option<Micros>,
    pub raise_notified: bool,
    pub clear_notified: bool,
}

pub type Raised = Option<AlarmRow>;

const COLUMNS: &str =
    "id, apartment_id, kind, urgency, raised_at, cleared_at, raise_notified, clear_notified";

fn alarm(row: &Row) -> Result<AlarmRow> {
    Ok(AlarmRow {
        id: row.int(0)?,
        apartment_id: row.text(1)?,
        kind: row.text(2)?,
        urgency: row.text(3)?,
        raised_at: row.time(4)?,
        cleared_at: row.opt_time(5)?,
        raise_notified: row.boolean(6)?,
        clear_notified: row.boolean(7)?,
    })
}

impl Store {
    /// The newest alarm of this kind, open or cleared.
    pub async fn latest_alarm(&self, apartment: &str, kind: &str) -> Result<Option<AlarmRow>> {
        let sql = format!(
            "SELECT {COLUMNS} FROM alarms WHERE apartment_id = ? AND kind = ? \
             ORDER BY raised_at DESC, id DESC LIMIT 1"
        );
        self.database()
            .fetch_optional(&sql, &args![apartment, kind])
            .await?
            .map(|row| alarm(&row))
            .transpose()
    }

    /// Opens an alarm, or `None` if one of this kind is already open: the
    /// partial unique index decides, so only one caller may notify.
    pub async fn raise_alarm(
        &self,
        apartment: &str,
        kind: &str,
        urgency: &str,
        raised_at: Micros,
    ) -> Result<Raised> {
        let mut tx = self.database().begin().await?;
        let conflict = match tx.backend() {
            Backend::MySql => "",
            _ => "ON CONFLICT (apartment_id, kind) WHERE cleared_at IS NULL DO NOTHING",
        };
        let inserted = tx
            .execute(
                &format!(
                    "INSERT INTO alarms (apartment_id, kind, urgency, raised_at, cleared_at, \
                     snoozed_until, raise_notified, clear_notified) \
                     VALUES (?, ?, ?, ?, NULL, NULL, ?, ?) {conflict}"
                ),
                &args![apartment, kind, urgency, raised_at, false, false],
            )
            .await;
        match inserted {
            Ok(0) => return Ok(None),
            Ok(_) => {}
            Err(error) if error.is_unique_violation() => return Ok(None),
            Err(error) => return Err(error),
        }
        let sql = format!(
            "SELECT {COLUMNS} FROM alarms WHERE apartment_id = ? AND kind = ? \
             AND cleared_at IS NULL"
        );
        let row = tx.fetch_optional(&sql, &args![apartment, kind]).await?;
        let raised = row.map(|row| alarm(&row)).transpose()?;
        tx.commit().await?;
        Ok(raised)
    }

    pub async fn clear_alarm(&self, id: i64, cleared_at: Micros) -> Result<()> {
        self.database()
            .execute(
                "UPDATE alarms SET cleared_at = ?, clear_notified = ? WHERE id = ?",
                &args![cleared_at, false, id],
            )
            .await?;
        Ok(())
    }

    pub async fn mark_alarm_raise_notified(&self, id: i64) -> Result<()> {
        self.database()
            .execute(
                "UPDATE alarms SET raise_notified = ? WHERE id = ?",
                &args![true, id],
            )
            .await?;
        Ok(())
    }

    pub async fn mark_alarm_clear_notified(&self, id: i64) -> Result<()> {
        self.database()
            .execute(
                "UPDATE alarms SET clear_notified = ? WHERE id = ?",
                &args![true, id],
            )
            .await?;
        Ok(())
    }
}
