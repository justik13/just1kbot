"""Add pending_device_limit & pending_from to vless_subscriptions and simplify order attention index.

Revision ID: 0050_standard_pending_downgrade
Revises: 0049_admin_search_indexes
Create Date: 2026-12-01 14:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0050_standard_pending_downgrade"
down_revision: str | Sequence[str] | None = "0049_admin_search_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("vless_subscriptions")}
    existing_checks = {
        chk["name"] for chk in inspector.get_check_constraints("vless_subscriptions")
    }

    if "pending_device_limit" not in existing_cols:
        op.add_column(
            "vless_subscriptions",
            sa.Column("pending_device_limit", sa.Integer(), nullable=True),
        )
    if "pending_from" not in existing_cols:
        op.add_column(
            "vless_subscriptions",
            sa.Column("pending_from", sa.DateTime(timezone=True), nullable=True),
        )
    if "ck_vless_subs_pending_device_limit" not in existing_checks:
        op.create_check_constraint(
            "ck_vless_subs_pending_device_limit",
            "vless_subscriptions",
            "pending_device_limit IS NULL OR (pending_device_limit >= 2 AND pending_device_limit <= 10)",
        )

    if bind and bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_orders_user_settlement_held;")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_orders_attention_flag;")
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_attention_flag "
                "ON orders (created_at DESC, id DESC) "
                "WHERE (metadata ->> 'requires_manual_review') = 'true';"
            )


def downgrade() -> None:
    bind = op.get_bind()
    if bind and bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_orders_attention_flag;")
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_attention_flag "
                "ON orders (created_at DESC, id DESC) "
                "WHERE (metadata ->> 'requires_manual_review') = 'true' "
                "OR (metadata ->> 'settlement_held') = 'true';"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_user_settlement_held "
                "ON orders (user_id) "
                "WHERE status = 'paid' AND (metadata ->> 'settlement_held') = 'true';"
            )

    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("vless_subscriptions")}
    existing_checks = {
        chk["name"] for chk in inspector.get_check_constraints("vless_subscriptions")
    }
    if "ck_vless_subs_pending_device_limit" in existing_checks:
        op.drop_constraint(
            "ck_vless_subs_pending_device_limit",
            "vless_subscriptions",
            type_="check",
        )
    if "pending_from" in existing_cols:
        op.drop_column("vless_subscriptions", "pending_from")
    if "pending_device_limit" in existing_cols:
        op.drop_column("vless_subscriptions", "pending_device_limit")
