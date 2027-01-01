"""Add server_incidents table for native server status and uptime history.

Revision ID: 0055_server_incidents
Revises: 0054_simplify_wi_sync
Create Date: 2027-01-01 21:35:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0055_server_incidents"
down_revision: str | Sequence[str] | None = "0054_simplify_wi_sync"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "server_incidents" in inspector.get_table_names():
        return

    op.create_table(
        "server_incidents",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("incident_key", sa.String(length=80), nullable=False),
        sa.Column("server_id", sa.Integer(), nullable=True),
        sa.Column("related_server_id", sa.Integer(), nullable=True),
        sa.Column("server_role", sa.String(length=30), nullable=False),
        sa.Column(
            "country_code",
            sa.String(length=4),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "server_name_snapshot",
            sa.String(length=255),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("scope", sa.String(length=20), nullable=False),
        sa.Column("severity", sa.String(length=20), nullable=False),
        sa.Column(
            "cause",
            sa.String(length=255),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "scope IN ('core', 'ingress', 'cdn', 'bridge')",
            name="ck_server_incidents_scope",
        ),
        sa.CheckConstraint(
            "severity IN ('down', 'partial')",
            name="ck_server_incidents_severity",
        ),
        sa.ForeignKeyConstraint(["server_id"], ["servers.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_server_incidents_open_key",
        "server_incidents",
        ["incident_key"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.create_index(
        "ix_server_incidents_started_at",
        "server_incidents",
        [sa.text("started_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_server_incidents_resolved_at",
        "server_incidents",
        ["resolved_at"],
        unique=False,
        postgresql_where=sa.text("resolved_at IS NOT NULL"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "server_incidents" not in inspector.get_table_names():
        return

    op.drop_index("ix_server_incidents_resolved_at", table_name="server_incidents")
    op.drop_index("ix_server_incidents_started_at", table_name="server_incidents")
    op.drop_index("uq_server_incidents_open_key", table_name="server_incidents")
    op.drop_table("server_incidents")
