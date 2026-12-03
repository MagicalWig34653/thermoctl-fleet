"""Maintenance access per gateway, thermoctl-fleet-mcp (specification section 7,
"Maintenance access"): grants, the request queue to the agent, personal MCP
tokens, the audit mirror -- and the new permission `maintenance.mcp` for the
"Administrator" role, which holds every permission by definition (0020).

The permission name is copied here on purpose, like in 0020: a migration must
not change when `fleet/permissions.py` grows later.
"""

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"

_ADMIN_ROLE_NAME = "Administrator"
_PERMISSION = "maintenance.mcp"


def upgrade() -> None:
    op.create_table(
        "maintenance_grants",
        sa.Column("grant_id", sa.String(length=32), primary_key=True),
        sa.Column("apartment_id", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(length=255), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("classes", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_by", sa.String(length=255), nullable=True),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("signature", sa.String(length=128), nullable=False),
    )
    op.create_index("ix_maintenance_grants_apartment_id", "maintenance_grants", ["apartment_id"])
    op.create_table(
        "maintenance_requests",
        sa.Column("request_id", sa.String(length=32), primary_key=True),
        sa.Column("apartment_id", sa.String(length=128), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("result_json", sa.Text(), nullable=True),
        sa.Column("result_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_maintenance_requests_apartment_id", "maintenance_requests", ["apartment_id"]
    )
    op.create_table(
        "maintenance_mcp_tokens",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index("ix_maintenance_mcp_tokens_user_id", "maintenance_mcp_tokens", ["user_id"])
    op.create_table(
        "maintenance_audit",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("person", sa.String(length=255), nullable=False),
        sa.Column("apartment_id", sa.String(length=128), nullable=False),
        sa.Column("grant_id", sa.String(length=32), nullable=True),
        sa.Column("tool", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
    )
    op.create_index("ix_maintenance_audit_apartment_id", "maintenance_audit", ["apartment_id"])

    roles = sa.table("ui_roles", sa.column("id", sa.Integer()), sa.column("name", sa.String()))
    role_permissions = sa.table(
        "ui_role_permissions",
        sa.column("role_id", sa.Integer()),
        sa.column("permission", sa.String()),
    )
    connection = op.get_bind()
    admin_id = connection.execute(
        sa.select(roles.c.id).where(roles.c.name == _ADMIN_ROLE_NAME)
    ).scalar_one_or_none()
    if admin_id is not None:
        connection.execute(
            role_permissions.insert().values(role_id=admin_id, permission=_PERMISSION)
        )


def downgrade() -> None:
    role_permissions = sa.table("ui_role_permissions", sa.column("permission", sa.String()))
    op.get_bind().execute(
        role_permissions.delete().where(role_permissions.c.permission == _PERMISSION)
    )
    op.drop_index("ix_maintenance_audit_apartment_id", table_name="maintenance_audit")
    op.drop_table("maintenance_audit")
    op.drop_index("ix_maintenance_mcp_tokens_user_id", table_name="maintenance_mcp_tokens")
    op.drop_table("maintenance_mcp_tokens")
    op.drop_index("ix_maintenance_requests_apartment_id", table_name="maintenance_requests")
    op.drop_table("maintenance_requests")
    op.drop_index("ix_maintenance_grants_apartment_id", table_name="maintenance_grants")
    op.drop_table("maintenance_grants")
