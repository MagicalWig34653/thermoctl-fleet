"""Last restore per apartment, shown next to the restore button (card 7B6FBD53).

A new table only: the previous release does not know it and runs unchanged.
No key and no tenant data, see `fleet.storage.RestoreStatusRecord`.
"""

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"


def upgrade() -> None:
    op.create_table(
        "restore_statuses",
        sa.Column("apartment_id", sa.String(128), primary_key=True),
        sa.Column("backup_id", sa.String(64), nullable=False),
        sa.Column("backup_created_at", sa.DateTime(), nullable=False),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("restore_statuses")
