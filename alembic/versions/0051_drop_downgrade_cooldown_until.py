"""Drop unused downgrade_cooldown_until column from vless_subscriptions.

Revision ID: 0051_drop_downgrade_cooldown_until
Revises: 0050_standard_pending_downgrade
Create Date: 2026-12-03 11:33:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0051_drop_downgrade_cooldown_until"
down_revision: str | Sequence[str] | None = "0050_standard_pending_downgrade"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("vless_subscriptions")}
    if "downgrade_cooldown_until" in existing_cols:
        op.drop_column("vless_subscriptions", "downgrade_cooldown_until")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("vless_subscriptions")}
    if "downgrade_cooldown_until" not in existing_cols:
        op.add_column(
            "vless_subscriptions",
            sa.Column("downgrade_cooldown_until", sa.DateTime(timezone=True), nullable=True),
        )
