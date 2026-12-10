"""Profile, session management and persisted settings (card DE463E28).

All new account/session columns accept NULL so the previous release can
continue to read and create users and sessions after this migration.
"""

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"


def upgrade() -> None:
    op.add_column("ui_users", sa.Column("display_name", sa.String(120), nullable=True))
    op.add_column("ui_users", sa.Column("email", sa.String(254), nullable=True))
    op.add_column("ui_sessions", sa.Column("user_agent", sa.String(255), nullable=True))
    op.add_column("ui_sessions", sa.Column("reauthenticated_at", sa.DateTime(), nullable=True))
    op.add_column("ui_sessions", sa.Column("pending_totp_secret", sa.Text(), nullable=True))
    op.create_table(
        "fleet_settings",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
    )
    op.execute(
        sa.text(
            "INSERT INTO ui_role_permissions (role_id, permission) "
            "SELECT id, 'settings.manage' FROM ui_roles WHERE name = 'Administrator'"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM ui_role_permissions WHERE permission = 'settings.manage'"))
    op.drop_table("fleet_settings")
    op.drop_column("ui_sessions", "pending_totp_secret")
    op.drop_column("ui_sessions", "reauthenticated_at")
    op.drop_column("ui_sessions", "user_agent")
    op.drop_column("ui_users", "email")
    op.drop_column("ui_users", "display_name")
