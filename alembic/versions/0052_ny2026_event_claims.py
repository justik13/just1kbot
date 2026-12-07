"""Add ny_event_claims table for New Year 2026 event state.

Revision ID: 0052_ny2026_event_claims
Revises: 0051_drop_downgrade_cooldown
Create Date: 2026-12-07 14:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0052_ny2026_event_claims"
down_revision: str | Sequence[str] | None = "0051_drop_downgrade_cooldown"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ny_event_claims",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("event_key", sa.String(length=32), nullable=False, server_default=sa.text("'ny2026'")),
        sa.Column("wrapped_viewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("box_prize_rub", sa.Integer(), nullable=True),
        sa.Column("box_opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gift_token", sa.String(length=32), nullable=True),
        sa.Column("gift_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gift_claimed_by_user_id", sa.Integer(), nullable=True),
        sa.Column("gift_claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(
            "box_prize_rub IS NULL OR box_prize_rub > 0",
            name="ck_ny_event_claims_box_prize_positive",
        ),
        sa.ForeignKeyConstraint(["gift_claimed_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("gift_token", name="uq_ny_event_claims_gift_token"),
        sa.UniqueConstraint("user_id", "event_key", name="uq_ny_event_claims_user_event"),
    )
    op.create_index("ix_ny_event_claims_event_key", "ny_event_claims", ["event_key"], unique=False)
    op.create_index(
        "ix_ny_event_claims_gift_claimed_by_user_id",
        "ny_event_claims",
        ["gift_claimed_by_user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ny_event_claims_gift_claimed_by_user_id", table_name="ny_event_claims")
    op.drop_index("ix_ny_event_claims_event_key", table_name="ny_event_claims")
    op.drop_table("ny_event_claims")
