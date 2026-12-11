"""Unit tests for Alembic migration sequence and SQLAlchemy models."""

import os
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from config.enums import (
    AccountLedgerEntryType,
    ServerHealthState,
    ServerLifecycleStatus,
    WhiteInternetStatus,
)
from database.models import (
    Server,
    UserDevice,
    VlessSubscription,
    WhiteInternetSubscription,
)


def test_alembic_single_head_and_linear_chain():
    repo_root = Path(__file__).resolve().parents[1]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"Expected exactly 1 Alembic head, found {heads}"
    bases = script.get_bases()
    assert len(bases) == 1, f"Expected exactly 1 Alembic base, found {bases}"
    revisions = list(script.walk_revisions(base="base", head="heads"))
    assert revisions, "Expected non-empty Alembic revision history"
    assert revisions[0].revision == heads[0]
    for rev in revisions:
        assert not isinstance(rev.down_revision, (tuple, list)), (
            f"Merge migration unexpected in linear chain: {rev.revision} -> {rev.down_revision}"
        )


def test_models_orm_columns_and_defaults():
    # Verify VlessSubscription schema
    vless_cols = {c.name for c in VlessSubscription.__table__.columns}
    assert "user_id" in vless_cols
    assert "uuid" in vless_cols
    assert "token" in vless_cols
    assert "is_active" in vless_cols
    assert "device_limit" in vless_cols
    assert "pending_device_limit" in vless_cols
    assert "pending_from" in vless_cols
    assert "pending_revoked_uuids" in vless_cols
    assert "last_synced_version" in vless_cols
    assert "last_synced_at" in vless_cols

    # Verify WhiteInternetSubscription schema: multi-hub architecture, no hub_server_id pinning
    wi_cols = {c.name for c in WhiteInternetSubscription.__table__.columns}
    assert "user_id" in wi_cols
    assert "uuid" in wi_cols
    assert "last_synced_version" in wi_cols
    assert "last_synced_at" in wi_cols
    assert "node_traffic_snapshots" in wi_cols
    assert "pending_revoked_uuids" in wi_cols
    assert "node_sync_state" not in wi_cols
    assert "provisioning_status" not in wi_cols
    assert "actual_version" not in wi_cols
    assert "hub_server_id" not in wi_cols, "hub_server_id must not exist in multi-hub WI model"

    # Verify UserDevice schema
    dev_cols = {c.name for c in UserDevice.__table__.columns}
    assert "user_id" in dev_cols
    assert "hwid" in dev_cols
    assert "device_uuid" in dev_cols
    assert "std_priority" in dev_cols
    assert "bi_priority" in dev_cols
    assert "first_seen_at" in dev_cols
    assert "os_version" in dev_cols
    assert "app_version" in dev_cols
    assert "monthly_std_bytes" in dev_cols
    assert "monthly_wi_bytes" in dev_cols
    assert "total_std_bytes" in dev_cols
    assert "total_wi_bytes" in dev_cols
    assert "traffic_cycle" in dev_cols

    # Verify Server schema
    server_cols = {c.name for c in Server.__table__.columns}
    assert "role" in server_cols
    assert "capabilities" in server_cols
    assert "health_state" in server_cols
    assert "xray_instance_epoch" in server_cols


def test_enums_consistency():
    assert WhiteInternetStatus.ACTIVE.value == "ACTIVE"
    assert WhiteInternetStatus.EXHAUSTED.value == "EXHAUSTED"
    assert WhiteInternetStatus.DISABLED.value == "DISABLED"
    assert ServerHealthState.ONLINE.value == "ONLINE"
    assert ServerHealthState.MANUAL_DISABLED.value == "MANUAL_DISABLED"
    assert ServerLifecycleStatus.ACTIVE.value == "ACTIVE"
    assert AccountLedgerEntryType.PAYMENT_CREDIT.value == "payment_credit"
    assert AccountLedgerEntryType.PURCHASE_DEBIT.value == "purchase_debit"


def _get_alembic_head_rev() -> str:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1
    return heads[0]


@pytest.mark.asyncio
async def test_live_postgres_alembic_head_and_core_tables():
    url = (os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip()
    is_ci = os.getenv("CI_TEST_MODE", "").strip().lower() == "true"
    if not url.startswith("postgresql+asyncpg://"):
        if is_ci:
            pytest.fail(f"Expected postgresql+asyncpg URL in CI_TEST_MODE, got {url!r}")
        pytest.skip("PostgreSQL TEST_DATABASE_URL not configured")

    expected_head = _get_alembic_head_rev()

    engine = create_async_engine(url, future=True)
    try:
        try:
            async with engine.connect() as conn:
                rev = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
                assert rev == expected_head
                for table in (
                    "users",
                    "servers",
                    "orders",
                    "account_ledger_entries",
                    "vless_subscriptions",
                    "white_internet_subscriptions",
                    "user_devices",
                    "device_registration_events",
                ):
                    reg = (
                        await conn.execute(
                            text("SELECT to_regclass(:tname)"), {"tname": f"public.{table}"}
                        )
                    ).scalar_one()
                    assert reg == table, f"Missing PostgreSQL table: {table}"
        except Exception as exc:
            if is_ci:
                raise
            pytest.skip(f"PostgreSQL unavailable locally: {exc}")
    finally:
        await engine.dispose()
