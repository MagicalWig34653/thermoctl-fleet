"""Store the latest anonymous Zigbee snapshot per gateway."""

from alembic import op
from sqlalchemy import Column, DateTime, Text

revision = "0023"
down_revision = "0022"


def upgrade() -> None:
    with op.batch_alter_table("apartments") as batch:
        batch.add_column(Column("zigbee_topology_at", DateTime(), nullable=True))
        batch.add_column(Column("zigbee_topology_json", Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("apartments") as batch:
        batch.drop_column("zigbee_topology_json")
        batch.drop_column("zigbee_topology_at")
