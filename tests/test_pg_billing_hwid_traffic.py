"""Live PostgreSQL integration tests for billing ledger, YooKassa webhooks, HWID devices, and WI traffic."""

from __future__ import annotations

import contextlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from sqlalchemy import delete, exists, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.handlers import webhook as webhook_handler
from config.enums import WhiteInternetStatus
from database.models import (
    AccountLedgerEntry,
    DeviceRegistrationEvent,
    Order,
    Server,
    User,
    UserDevice,
    WebhookInbox,
    WhiteInternetSubscription,
)
from database.repositories import account_ledger_repo, user_devices_repo, white_internet_repo
from database.repositories.account_ledger_repo import (
    AccountLedgerConflictError,
    AccountLedgerInvariantError,
    InsufficientAccountBalanceError,
)
from scripts.audit_invariants import run_all_invariants


async def _open_pg_sessionmaker():
    url = (os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip()
    is_ci = os.getenv("CI_TEST_MODE", "").strip().lower() == "true"
    if not url.startswith("postgresql+asyncpg://"):
        if is_ci:
            pytest.fail(f"Expected postgresql+asyncpg URL in CI_TEST_MODE, got {url!r}")
        pytest.skip("PostgreSQL TEST_DATABASE_URL not configured")
    engine = create_async_engine(url, future=True)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await engine.dispose()
        if is_ci:
            pytest.fail(f"PostgreSQL must be reachable in CI_TEST_MODE: {exc}")
        pytest.skip(f"PostgreSQL unavailable locally: {exc}")
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _cleanup_pg_fixtures(
    sm: async_sessionmaker,
    *,
    user_ids: list[int] | None = None,
    server_ids: list[int] | None = None,
    event_keys: list[str] | None = None,
) -> None:
    async with sm() as session:
        if event_keys:
            await session.execute(
                delete(WebhookInbox).where(WebhookInbox.event_key.in_(event_keys))
            )
        if user_ids:
            await session.execute(
                delete(DeviceRegistrationEvent).where(DeviceRegistrationEvent.user_id.in_(user_ids))
            )
            await session.execute(delete(UserDevice).where(UserDevice.user_id.in_(user_ids)))
            await session.execute(
                delete(WhiteInternetSubscription).where(WhiteInternetSubscription.user_id.in_(user_ids))
            )
            has_ledger = exists(
                select(AccountLedgerEntry.id).where(AccountLedgerEntry.user_id == User.id)
            )
            deletable_users = list(
                (
                    await session.scalars(
                        select(User.id).where(User.id.in_(user_ids), ~has_ledger)
                    )
                ).all()
            )
            if deletable_users:
                await session.execute(delete(Order).where(Order.user_id.in_(deletable_users)))
                await session.execute(delete(User).where(User.id.in_(deletable_users)))
        if server_ids:
            await session.execute(delete(Server).where(Server.id.in_(server_ids)))
        await session.commit()


def _unique_tg_id() -> int:
    return int.from_bytes(uuid.uuid4().bytes[:6], "big") + 10_000_000


@pytest.mark.asyncio
async def test_live_pg_account_ledger_buckets_debt_and_idempotency():
    engine, sm = await _open_pg_sessionmaker()
    user_ids: list[int] = []
    try:
        async with sm() as session:
            user = User(telegram_id=_unique_tg_id(), username="ledger_pg")
            session.add(user)
            await session.flush()
            user_ids.append(user.id)

            ord_topup = Order(
                user_id=user.id,
                service_type="topup",
                amount_rub=Decimal("100.00"),
                status="paid",
                payment_method="yookassa",
            )
            ord_buy = Order(
                user_id=user.id,
                service_type="standard",
                amount_rub=Decimal("80.00"),
                status="paid",
                payment_method="wallet",
            )
            session.add_all([ord_topup, ord_buy])
            await session.flush()

            # 1. Credit real=100 + bonus=50 (bonus credit idempotency)
            _, created1 = await account_ledger_repo.create_order_credit(
                session, user_id=user.id, amount_rub=Decimal("100.00"), order_id=ord_topup.id
            )
            _, created_dup = await account_ledger_repo.create_order_credit(
                session, user_id=user.id, amount_rub=Decimal("100.00"), order_id=ord_topup.id
            )
            assert created1 is True and created_dup is False

            await account_ledger_repo.create_admin_adjustment(
                session,
                user_id=user.id,
                signed_amount=50,
                idempotency_key=f"test-bonus:{ord_topup.id}",
                metadata={"source": "test"},
                locked_user=user,
            )

            # 2. Purchase 80 -> consumes bonus=50 first, real=30 second
            _, deb_created = await account_ledger_repo.create_order_debit(
                session, user_id=user.id, amount_rub=80, order_id=ord_buy.id, locked_user=user
            )
            _, deb_dup = await account_ledger_repo.create_order_debit(
                session, user_id=user.id, amount_rub=80, order_id=ord_buy.id, locked_user=user
            )
            assert deb_created is True and deb_dup is False

            with pytest.raises(AccountLedgerConflictError):
                await account_ledger_repo.create_order_debit(
                    session, user_id=user.id, amount_rub=90, order_id=ord_buy.id, locked_user=user
                )

            bal = await account_ledger_repo.get_account_balance(session, user_id=user.id)
            assert bal.bonus_position == Decimal("0.00")
            assert bal.real_position == Decimal("70.00")
            assert bal.available == Decimal("70.00")

            # Cannot spend more than available
            ord_over = Order(
                user_id=user.id,
                service_type="standard",
                amount_rub=Decimal("200.00"),
                status="pending",
                payment_method="wallet",
            )
            session.add(ord_over)
            await session.flush()
            with pytest.raises(InsufficientAccountBalanceError):
                await account_ledger_repo.create_order_debit(
                    session, user_id=user.id, amount_rub=200, order_id=ord_over.id, locked_user=user
                )

            # 3. Refund cannot exceed original payment_credit
            with pytest.raises(AccountLedgerInvariantError):
                await account_ledger_repo.create_order_refund_debit(
                    session,
                    user_id=user.id,
                    amount_rub=Decimal("101"),
                    order_id=ord_topup.id,
                    refund_id="ref_too_big",
                )

            # Full 100 refund puts real into -30 debt and freezes any bonus
            await account_ledger_repo.create_admin_adjustment(
                session,
                user_id=user.id,
                signed_amount=20,
                idempotency_key=f"test-bonus2:{ord_topup.id}",
                metadata={"source": "test"},
                locked_user=user,
            )
            await account_ledger_repo.create_order_refund_debit(
                session,
                user_id=user.id,
                amount_rub=Decimal("100"),
                order_id=ord_topup.id,
                refund_id="ref_full",
            )
            bal_debt = await account_ledger_repo.get_account_balance(session, user_id=user.id)
            assert bal_debt.real_position == Decimal("-30.00")
            assert bal_debt.debt == Decimal("30.00")
            assert bal_debt.available == Decimal("0.00")

            # 4. Debt forgiveness restores real=0 and unfreezes bonus=20
            await account_ledger_repo.forgive_real_debt(
                session, user_id=user.id, amount_rub=30, admin_telegram_id=1
            )
            bal_after = await account_ledger_repo.get_account_balance(session, user_id=user.id)
            assert bal_after.real_position == Decimal("0.00")
            assert bal_after.debt == Decimal("0.00")
            assert bal_after.bonus_available == Decimal("20.00")

            # 5. Append-only DB trigger blocks DELETE on account_ledger_entries
            with pytest.raises(IntegrityError):
                async with session.begin_nested():
                    await session.execute(
                        delete(AccountLedgerEntry).where(AccountLedgerEntry.user_id == user.id)
                    )
            await session.commit()

        async with sm() as session:
            inv_results = await run_all_invariants(session)
            assert all(r.passed for r in inv_results), [r for r in inv_results if not r.passed]
    finally:
        await _cleanup_pg_fixtures(sm, user_ids=user_ids)
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_pg_yookassa_webhook_topup_referral_idempotency_and_refund():
    import hashlib
    import json

    engine, sm = await _open_pg_sessionmaker()
    user_ids: list[int] = []
    event_keys: list[str] = []
    try:
        async with sm() as session:
            referrer = User(telegram_id=_unique_tg_id(), username="ref_parent")
            session.add(referrer)
            await session.flush()
            user_ids.append(referrer.id)

            purchaser = User(
                telegram_id=_unique_tg_id(),
                username="ref_child",
                referred_by=referrer.telegram_id,
            )
            session.add(purchaser)
            await session.flush()
            user_ids.append(purchaser.id)

            order = Order(
                user_id=purchaser.id,
                service_type="topup",
                amount_rub=Decimal("200.00"),
                status="pending",
                payment_method="yookassa",
                external_id=f"pay_{uuid.uuid4().hex[:10]}",
            )
            session.add(order)
            await session.commit()
            order_id = order.id
            ext_id = order.external_id
            referrer_id = referrer.id
            purchaser_id = purchaser.id

        pay_payload = {
            "type": "notification",
            "event": "payment.succeeded",
            "object": {
                "id": ext_id,
                "status": "succeeded",
                "amount": {"value": "200.00", "currency": "RUB"},
                "metadata": {"order_id": str(order_id)},
            },
        }
        ref_payload = {
            "type": "notification",
            "event": "refund.succeeded",
            "object": {
                "id": f"ref_{uuid.uuid4().hex[:10]}",
                "payment_id": ext_id,
                "status": "succeeded",
                "amount": {"value": "200.00", "currency": "RUB"},
                "metadata": {"order_id": str(order_id)},
            },
        }
        for pl in (pay_payload, ref_payload):
            canon = json.dumps(pl, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            event_keys.append(hashlib.sha256(canon.encode()).hexdigest())

        @contextlib.asynccontextmanager
        async def _pg_scope():
            async with sm() as s:
                try:
                    yield s
                    await s.commit()
                except Exception:
                    await s.rollback()
                    raise

        def _make_yk_req(body: dict, ip: str) -> web.Request:
            req = make_mocked_request(
                "POST",
                "/webhook/yookassa",
                headers={"Content-Type": "application/json"},
            )
            req.json = AsyncMock(return_value=body)  # type: ignore[method-assign]
            return req

        with (
            patch.object(webhook_handler, "session_scope", _pg_scope),
            patch.object(webhook_handler, "dispatch_yookassa_notifications", AsyncMock()),
            patch.object(webhook_handler, "_is_yookassa_ip", side_effect=lambda ip: ip == "185.71.76.5"),
        ):
            # 1. Untrusted IP -> 404
            with patch.object(webhook_handler, "_get_real_ip", return_value="10.20.30.40"):
                r_bad = await webhook_handler.yookassa_webhook_handler(_make_yk_req(pay_payload, "10.20.30.40"))
                assert r_bad.status == 404

            # 2. Trusted IP payment.succeeded + duplicate delivery
            with patch.object(webhook_handler, "_get_real_ip", return_value="185.71.76.5"):
                r_ok = await webhook_handler.yookassa_webhook_handler(_make_yk_req(pay_payload, "185.71.76.5"))
                assert r_ok.status == 200
                r_dup = await webhook_handler.yookassa_webhook_handler(_make_yk_req(pay_payload, "185.71.76.5"))
                assert r_dup.status == 200

        async with sm() as session:
            ord_db = await session.get(Order, order_id)
            assert ord_db is not None and ord_db.status == "paid"
            p_bal = await account_ledger_repo.get_account_balance(session, user_id=purchaser_id)
            r_bal = await account_ledger_repo.get_account_balance(session, user_id=referrer_id)
            assert p_bal.real_position == Decimal("200.00")
            # 15% of 200 = 30 bonus rubles credited once
            assert r_bal.bonus_position == Decimal("30.00")
            credit_count = (
                await session.scalars(
                    select(AccountLedgerEntry).where(
                        AccountLedgerEntry.order_id == order_id,
                        AccountLedgerEntry.entry_type == "payment_credit",
                    )
                )
            ).all()
            assert len(credit_count) == 1

        # 3. Refund webhook marks manual review & status=refunded without auto-creating refund_debit
        with (
            patch.object(webhook_handler, "session_scope", _pg_scope),
            patch.object(webhook_handler, "dispatch_yookassa_notifications", AsyncMock()),
            patch.object(webhook_handler, "_is_yookassa_ip", return_value=True),
            patch.object(webhook_handler, "_get_real_ip", return_value="185.71.76.5"),
        ):
            r_ref = await webhook_handler.yookassa_webhook_handler(_make_yk_req(ref_payload, "185.71.76.5"))
            assert r_ref.status == 200
            r_ref_dup = await webhook_handler.yookassa_webhook_handler(_make_yk_req(ref_payload, "185.71.76.5"))
            assert r_ref_dup.status == 200

        async with sm() as session:
            ord_ref = await session.get(Order, order_id)
            assert ord_ref is not None and ord_ref.status == "refunded"
            assert (ord_ref.metadata_ or {}).get("requires_manual_review") is True
            p_bal_after = await account_ledger_repo.get_account_balance(session, user_id=purchaser_id)
            assert p_bal_after.real_position == Decimal("200.00")
    finally:
        await _cleanup_pg_fixtures(sm, user_ids=user_ids, event_keys=event_keys)
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_pg_hwid_device_limits_churn_and_wi_traffic_quota():
    engine, sm = await _open_pg_sessionmaker()
    user_ids: list[int] = []
    server_ids: list[int] = []
    try:
        async with sm() as session:
            user = User(telegram_id=_unique_tg_id(), username="hwid_traffic_pg")
            session.add(user)
            await session.flush()
            user_ids.append(user.id)

            srv = Server(
                name=f"test-pg-wi-{uuid.uuid4().hex[:6]}",
                role="ru_hub",
                api_url=f"https://wi-pg-{uuid.uuid4().hex[:6]}.example.test:8444",
                api_key="test-key",
                xray_instance_epoch="ep-1",
            )
            session.add(srv)
            await session.flush()
            server_ids.append(srv.id)

            wi_sub = WhiteInternetSubscription(
                user_id=user.id,
                token=uuid.uuid4().hex,
                uuid=str(uuid.uuid4()),
                status=WhiteInternetStatus.ACTIVE,
                expires_at=datetime.now(timezone.utc) + timedelta(days=20),
                base_traffic_bytes=1000,
                extra_traffic_bytes=0,
                device_limit=1,
            )
            session.add(wi_sub)
            await session.commit()
            user_id, srv_id, wi_sub_id = user.id, srv.id, wi_sub.id

        # 1. HWID registration, slot_limit, deletion, and rolling 24h churn_limit (1 + 2 = 3)
        async with sm() as session:
            ok1, is_new1, cnt1, lim1, reason1 = await user_devices_repo.register_user_device(
                session, user_id, "hwid-a", max_devices=1
            )
            assert (ok1, is_new1, cnt1, lim1, reason1) == (True, True, 1, 1, None)

            # Same HWID refreshes without creating duplicate
            ok1_again, is_new_again, *_ = await user_devices_repo.register_user_device(
                session, user_id, "hwid-a", max_devices=1
            )
            assert ok1_again is True and is_new_again is False

            # Second HWID hits slot_limit=1
            ok2, _, cnt2, _, reason2 = await user_devices_repo.register_user_device(
                session, user_id, "hwid-b", max_devices=1
            )
            assert ok2 is False and cnt2 == 1 and reason2 == "slot_limit"

            # Remove and cycle new HWIDs until rolling 24h churn_limit (3) is reached
            await session.execute(delete(UserDevice).where(UserDevice.user_id == user_id))
            assert (await user_devices_repo.register_user_device(session, user_id, "hwid-b", 1))[0] is True
            await session.execute(delete(UserDevice).where(UserDevice.user_id == user_id))
            assert (await user_devices_repo.register_user_device(session, user_id, "hwid-c", 1))[0] is True
            await session.execute(delete(UserDevice).where(UserDevice.user_id == user_id))

            ok4, _, _, _, reason4 = await user_devices_repo.register_user_device(
                session, user_id, "hwid-d", max_devices=1
            )
            assert ok4 is False and reason4 == "churn_limit"
            await session.commit()

        # Re-bind single device to track per-device WI traffic
        async with sm() as session:
            await session.execute(
                delete(DeviceRegistrationEvent).where(DeviceRegistrationEvent.user_id == user_id)
            )
            await session.execute(delete(UserDevice).where(UserDevice.user_id == user_id))
            await user_devices_repo.register_user_device(session, user_id, "hwid-main", max_devices=1)
            dev = await session.scalar(select(UserDevice).where(UserDevice.user_id == user_id))
            assert dev is not None
            dev_uuid = dev.device_uuid
            await session.commit()

        # 2. WI traffic metering: initial -> monotonic -> counter reset on same epoch -> epoch change -> EXHAUSTED + overage
        async with sm() as session:
            d1, ex1 = await white_internet_repo.record_wi_traffic_atomic(
                session, wi_sub_id, srv_id, dev_uuid, 100, 400, "ep-1"
            )
            assert (d1, ex1) == (400, False)

            d2, ex2 = await white_internet_repo.record_wi_traffic_atomic(
                session, wi_sub_id, srv_id, dev_uuid, 150, 600, "ep-1"
            )
            assert (d2, ex2) == (200, False)

            # Counter reset on same epoch (e.g. counter drop 600 -> 150) counts 150 delta
            d3, ex3 = await white_internet_repo.record_wi_traffic_atomic(
                session, wi_sub_id, srv_id, dev_uuid, 50, 150, "ep-1"
            )
            assert (d3, ex3) == (150, False)

            # New epoch + exceeding 1000 quota (750 + 400 = 1150 -> 150 overage, EXHAUSTED)
            d4, ex4 = await white_internet_repo.record_wi_traffic_atomic(
                session, wi_sub_id, srv_id, dev_uuid, 80, 400, "ep-2"
            )
            assert (d4, ex4) == (400, True)

            sub_db = await session.get(WhiteInternetSubscription, wi_sub_id)
            assert sub_db is not None
            assert sub_db.status == WhiteInternetStatus.EXHAUSTED
            assert sub_db.traffic_used_bytes == 1150
            assert sub_db.traffic_overage_bytes == 150
            assert sub_db.desired_version == 2

            dev_db = await session.scalar(select(UserDevice).where(UserDevice.user_id == user_id))
            assert dev_db is not None
            assert dev_db.total_wi_bytes == 1150
            assert dev_db.monthly_wi_bytes == 1150
            await session.commit()

        async with sm() as session:
            inv_results = await run_all_invariants(session)
            assert all(r.passed for r in inv_results), [r for r in inv_results if not r.passed]
    finally:
        await _cleanup_pg_fixtures(sm, user_ids=user_ids, server_ids=server_ids)
        await engine.dispose()
