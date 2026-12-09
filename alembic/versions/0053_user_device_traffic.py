"""Add per-device traffic counters and monthly cycle to user_devices.

Revision ID: 0053_user_device_traffic
Revises: 0052_ny2026_event_claims
Create Date: 2026-12-10 04:05:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0053_user_device_traffic"
down_revision: str | Sequence[str] | None = "0052_ny2026_event_claims"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_devices",
        sa.Column(
            "monthly_std_bytes",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "user_devices",
        sa.Column(
            "monthly_wi_bytes",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "user_devices",
        sa.Column(
            "total_std_bytes",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "user_devices",
        sa.Column(
            "total_wi_bytes",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "user_devices",
        sa.Column("traffic_cycle", sa.String(length=7), nullable=True),
    )
    op.create_check_constraint(
        "ck_user_devices_traffic_nonnegative",
        "user_devices",
        "monthly_std_bytes >= 0 AND monthly_wi_bytes >= 0 "
        "AND total_std_bytes >= 0 AND total_wi_bytes >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_user_devices_traffic_nonnegative",
        "user_devices",
        type_="check",
    )
    op.drop_column("user_devices", "traffic_cycle")
    op.drop_column("user_devices", "total_wi_bytes")
    op.drop_column("user_devices", "total_std_bytes")
    op.drop_column("user_devices", "monthly_wi_bytes")
    op.drop_column("user_devices", "monthly_std_bytes")
