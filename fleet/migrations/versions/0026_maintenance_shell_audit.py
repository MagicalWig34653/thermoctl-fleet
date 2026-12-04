"""Restricted maintenance shell (card 068303EB): the audit mirror gets the command
that was run and its exit code. Both columns are nullable, so the previous release
writes its rows as before (N-1). The command's output is never stored."""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"


def upgrade() -> None:
    op.add_column("maintenance_audit", sa.Column("command", sa.Text(), nullable=True))
    op.add_column("maintenance_audit", sa.Column("exit_code", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("maintenance_audit", "exit_code")
    op.drop_column("maintenance_audit", "command")
