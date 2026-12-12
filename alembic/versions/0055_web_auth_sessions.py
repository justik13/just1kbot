from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0055_web_auth_sessions"
down_revision: str | Sequence[str] | None = "0054_simplify_wi_sync"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the `web_auth_tokens` and `web_sessions` tables.

    `web_auth_tokens` stores hashed one-time browser login tokens issued from
    Telegram Mini App. `web_sessions` stores hashed, revocable 60-day browser
    sessions together with a minimized device label and expiry timestamps.
    """
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())

    if "web_auth_tokens" not in existing:
        op.create_table(
            "web_auth_tokens",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_web_auth_tokens_user_id", "web_auth_tokens", ["user_id"])
        op.create_index("ix_web_auth_tokens_expires_at", "web_auth_tokens", ["expires_at"])

    if "web_sessions" not in existing:
        op.create_table(
            "web_sessions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("session_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column(
                "device_label",
                sa.String(length=64),
                nullable=False,
                server_default=sa.text("'Браузер'"),
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_web_sessions_user_id", "web_sessions", ["user_id"])
        op.create_index("ix_web_sessions_expires_at", "web_sessions", ["expires_at"])
        op.create_index(
            "ix_web_sessions_user_active",
            "web_sessions",
            ["user_id", "expires_at"],
            postgresql_where=sa.text("revoked_at IS NULL"),
        )


def downgrade() -> None:
    """Drop the `web_auth_tokens` and `web_sessions` tables."""
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())

    if "web_sessions" in existing:
        op.drop_index("ix_web_sessions_user_active", table_name="web_sessions", if_exists=True)
        op.drop_index("ix_web_sessions_expires_at", table_name="web_sessions", if_exists=True)
        op.drop_index("ix_web_sessions_user_id", table_name="web_sessions", if_exists=True)
        op.drop_table("web_sessions")

    if "web_auth_tokens" in existing:
        op.drop_index("ix_web_auth_tokens_expires_at", table_name="web_auth_tokens", if_exists=True)
        op.drop_index("ix_web_auth_tokens_user_id", table_name="web_auth_tokens", if_exists=True)
        op.drop_table("web_auth_tokens")