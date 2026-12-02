"""external_backups table and external_instances.backup_requested_at (card
6ADE9278, step 2).

Metadata of the encrypted backups an external thermoctl instance uploads; the
bytes themselves live on disk (`fleet.backup_storage.BackupBlobStorage`), exactly
like the apartment backups (`0010_backups.py`). `backup_requested_at` is the
"Backup jetzt" flag the landlord sets in the UI; the upload clears it.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "external_backups",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("backup_id", sa.String(length=64), nullable=False),
        sa.Column("instance_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("storage_path", sa.String(length=512), nullable=False),
    )
    op.create_index("ix_external_backups_backup_id", "external_backups", ["backup_id"], unique=True)
    op.create_index("ix_external_backups_instance_id", "external_backups", ["instance_id"])
    with op.batch_alter_table("external_instances") as batch:
        batch.add_column(sa.Column("backup_requested_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("external_instances") as batch:
        batch.drop_column("backup_requested_at")
    op.drop_index("ix_external_backups_instance_id", table_name="external_backups")
    op.drop_index("ix_external_backups_backup_id", table_name="external_backups")
    op.drop_table("external_backups")
