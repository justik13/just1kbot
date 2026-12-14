"""Simplify White Internet subscription sync state to match Standard model.

Revision ID: 0054_simplify_wi_sync
Revises: 0053_user_device_traffic
Create Date: 2026-12-10 15:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0054_simplify_wi_sync"
down_revision: str | Sequence[str] | None = "0053_user_device_traffic"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {
        col["name"] for col in inspector.get_columns("white_internet_subscriptions")
    }
    existing_checks = {
        chk["name"]
        for chk in inspector.get_check_constraints("white_internet_subscriptions")
    }

    op.execute(
        "UPDATE white_internet_subscriptions "
        "SET status = 'ACTIVE' "
        "WHERE status = 'PENDING'"
    )

    if "last_synced_version" not in existing_cols:
        op.add_column(
            "white_internet_subscriptions",
            sa.Column(
                "last_synced_version",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
        )

    if "actual_version" in existing_cols and "provisioning_status" in existing_cols:
        op.execute(
            "UPDATE white_internet_subscriptions "
            "SET last_synced_version = CASE "
            "WHEN provisioning_status IN ('ACTIVE', 'SYNCED_INACTIVE') THEN GREATEST(COALESCE(actual_version, 0), 0) "
            "ELSE 0 END"
        )
    elif "actual_version" in existing_cols:
        op.execute(
            "UPDATE white_internet_subscriptions "
            "SET last_synced_version = GREATEST(COALESCE(actual_version, 0), 0)"
        )

    op.execute(
        "ALTER TABLE white_internet_subscriptions "
        "DROP CONSTRAINT IF EXISTS ck_white_internet_subscriptions_status"
    )
    op.create_check_constraint(
        "ck_white_internet_subscriptions_status",
        "white_internet_subscriptions",
        "status IN ('ACTIVE', 'EXHAUSTED', 'EXPIRED', 'DISABLED')",
    )
    op.alter_column(
        "white_internet_subscriptions",
        "status",
        existing_type=sa.String(length=20),
        nullable=False,
        server_default=sa.text("'ACTIVE'"),
    )

    bind.exec_driver_sql("DROP INDEX IF EXISTS uq_white_internet_live_user")
    op.create_index(
        "uq_white_internet_live_user",
        "white_internet_subscriptions",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('ACTIVE', 'EXHAUSTED')"),
    )

    if "ck_white_internet_subscriptions_provisioning_status" in existing_checks:
        op.execute(
            "ALTER TABLE white_internet_subscriptions "
            "DROP CONSTRAINT IF EXISTS ck_white_internet_subscriptions_provisioning_status"
        )

    for col_name in ("provisioning_status", "node_sync_state", "actual_version"):
        if col_name in existing_cols:
            op.drop_column("white_internet_subscriptions", col_name)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {
        col["name"] for col in inspector.get_columns("white_internet_subscriptions")
    }

    if "provisioning_status" not in existing_cols:
        op.add_column(
            "white_internet_subscriptions",
            sa.Column(
                "provisioning_status",
                sa.String(length=30),
                nullable=False,
                server_default=sa.text("'PENDING_CREATE'"),
            ),
        )
    if "actual_version" not in existing_cols:
        op.add_column(
            "white_internet_subscriptions",
            sa.Column(
                "actual_version",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
        )
    if "node_sync_state" not in existing_cols:
        op.add_column(
            "white_internet_subscriptions",
            sa.Column(
                "node_sync_state",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
        )

    if "last_synced_version" in existing_cols:
        op.execute(
            "UPDATE white_internet_subscriptions "
            "SET actual_version = GREATEST(COALESCE(last_synced_version, 0), 0), "
            "provisioning_status = CASE "
            "WHEN status = 'ACTIVE' AND last_synced_version >= desired_version THEN 'ACTIVE' "
            "WHEN status = 'ACTIVE' THEN 'PENDING_UPDATE' "
            "WHEN last_synced_version >= desired_version THEN 'SYNCED_INACTIVE' "
            "ELSE 'PENDING_DELETE' END"
        )

    op.execute(
        "ALTER TABLE white_internet_subscriptions "
        "DROP CONSTRAINT IF EXISTS ck_white_internet_subscriptions_provisioning_status"
    )
    op.create_check_constraint(
        "ck_white_internet_subscriptions_provisioning_status",
        "white_internet_subscriptions",
        "provisioning_status IN ('PENDING_CREATE', 'ACTIVE', 'PENDING_UPDATE', 'PENDING_DELETE', 'SYNCED_INACTIVE', 'FAILED')",
    )

    bind.exec_driver_sql("DROP INDEX IF EXISTS uq_white_internet_live_user")
    op.create_index(
        "uq_white_internet_live_user",
        "white_internet_subscriptions",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING', 'ACTIVE', 'EXHAUSTED')"),
    )

    op.alter_column(
        "white_internet_subscriptions",
        "status",
        existing_type=sa.String(length=20),
        nullable=False,
        server_default=sa.text("'PENDING'"),
    )
    op.execute(
        "ALTER TABLE white_internet_subscriptions "
        "DROP CONSTRAINT IF EXISTS ck_white_internet_subscriptions_status"
    )
    op.create_check_constraint(
        "ck_white_internet_subscriptions_status",
        "white_internet_subscriptions",
        "status IN ('PENDING', 'ACTIVE', 'EXHAUSTED', 'EXPIRED', 'DISABLED')",
    )

    if "last_synced_version" in existing_cols:
        op.drop_column("white_internet_subscriptions", "last_synced_version")
