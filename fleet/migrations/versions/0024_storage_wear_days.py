"""eMMC wear telemetry per gateway and day (card 027AE586)."""

from alembic import op
from sqlalchemy import BigInteger, Column, Date, DateTime, Integer, String

revision = "0024"
down_revision = "0023"


def upgrade() -> None:
    op.create_table(
        "storage_wear_days",
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("apartment_id", String(128), nullable=False),
        Column("day", Date(), nullable=False),
        Column("medium", String(8), nullable=False),
        Column("life_time_a", Integer, nullable=True),
        Column("life_time_b", Integer, nullable=True),
        Column("pre_eol", Integer, nullable=True),
        Column("fs_errors", Integer, nullable=True),
        Column("written_bytes", BigInteger, nullable=False),
        Column("last_counter", BigInteger, nullable=True),
        Column("last_sent_at", DateTime(), nullable=False),
    )
    op.create_index(
        "ux_storage_wear_days_apartment_id_day",
        "storage_wear_days",
        ["apartment_id", "day"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ux_storage_wear_days_apartment_id_day", table_name="storage_wear_days")
    op.drop_table("storage_wear_days")
