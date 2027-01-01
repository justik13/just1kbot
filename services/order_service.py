"""Order lifecycle management service for clean topup + savepoint auto-purchase billing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
import math
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from bot import texts
from config.constants import (
    MIN_TOPUP_RUB,
    REFERRAL_WELCOME_DISCOUNT_PERCENT,
    STANDARD_MAX_DEVICES,
    STANDARD_MAX_EXPIRY_DAYS,
    STANDARD_MIN_DEVICES,
    STANDARD_PLANS,
    VPN_ACCESS_GRACE_HOURS,
)
from config.enums import OrderStatus
from config.tariffs import (
    calculate_standard_price,
    calculate_standard_upgrade_price,
)
from database.connection import savepoint
from database.models import Order, User
from database.repositories.account_ledger_repo import (
    InsufficientAccountBalanceError,
    acquire_user_account_lock,
    create_order_credit,
    create_order_debit,
    get_account_balance,
)
from database.repositories.servers_repo import has_available_service_capacity
from database.repositories.user_devices_repo import count_active_user_devices
from database.repositories.users_repo import is_eligible_for_referral_first_discount
from database.repositories.white_internet_repo import (
    get_subscription_by_user_id as get_wi_sub_by_user_id,
)
from integrations.payment_gateways.base import PaymentCreationAmbiguousError, PaymentStatusResult
from integrations.payment_gateways.factory import get_payment_gateway
from services.fulfillment_service import FulfillmentFailedError, FulfillmentService
from services.order_notifications import mark_notify_pending
from services.promo_discount import (
    calculate_effective_discount,
    load_promo_discount_config,
)
from utils.datetime_helpers import is_permanent_subscription, now_utc

logger = logging.getLogger(__name__)

_DEFAULT_PAYMENT_EXPIRY_MINUTES = 65
_MAX_PENDING_CREATIONS_10M = 10


class AccountDebtBlockedError(Exception):
    pass


class FinancialHoldBlockedError(Exception):
    pass


class ServiceUnavailableError(Exception):
    pass


class PaymentRetryRequiredError(ValueError):
    pass


@dataclass(frozen=True)
class WebhookProcessResult:
    order: Order | None
    newly_paid: bool = False
    refund_alert_needed: bool = False
    amount_mismatch: bool = False


@dataclass(frozen=True)
class GatewayStatusApplyResult:
    order: Order
    newly_paid: bool = False
    refund_alert_needed: bool = False
    manual_review_alert: dict[str, object] | None = None


def extract_manual_review_alert(
    order: Order | None,
    *,
    require_mismatch_key: bool = False,
) -> dict[str, object] | None:
    """Build a one-time admin alert payload for quarantined/mismatched orders.

    Marks ``mismatch_alert_sent = True`` on ``order.metadata_`` so repeated
    webhook/reconciliation/check passes never duplicate the alert.
    """
    if order is None:
        return None
    order_meta = dict(order.metadata_ or {})
    if order_meta.get("mismatch_alert_sent"):
        return None

    has_mismatch_key = bool(
        order_meta.get("payment_amount_mismatch")
        or order_meta.get("refund_amount_mismatch")
        or order_meta.get("payment_mismatch_reason")
        or order_meta.get("payment_id_mismatch")
        or order_meta.get("refund_payment_id_mismatch")
        or order_meta.get("cancel_payment_id_mismatch")
        or order_meta.get("late_payment_after_refund_on_canceled")
        or order_meta.get("late_payment_after_api_refund")
        or order_meta.get("late_payment_attempt_rejected")
        or order_meta.get("underpaid")
    )
    if require_mismatch_key:
        if not (order_meta.get("requires_manual_review") and has_mismatch_key):
            return None
    else:
        if not (has_mismatch_key or order_meta.get("requires_manual_review")):
            return None

    reason = (
        order_meta.get("payment_amount_mismatch")
        or order_meta.get("refund_amount_mismatch")
        or order_meta.get("payment_mismatch_reason")
        or order_meta.get("payment_id_mismatch")
        or order_meta.get("refund_payment_id_mismatch")
        or order_meta.get("cancel_payment_id_mismatch")
        or (
            f"late_payment_after_refund_on_canceled: {order_meta.get('late_payment_after_refund_on_canceled')}"
            if order_meta.get("late_payment_after_refund_on_canceled")
            else None
        )
        or (
            f"late_payment_after_api_refund: {order_meta.get('late_payment_after_api_refund')}"
            if order_meta.get("late_payment_after_api_refund")
            else None
        )
        or (
            f"late_payment_attempt_rejected: {order_meta.get('late_payment_attempt_rejected')}"
            if order_meta.get("late_payment_attempt_rejected")
            else None
        )
        or order_meta.get("manual_review_reason")
        or "requires_manual_review"
    )
    order_meta["mismatch_alert_sent"] = True
    order.metadata_ = order_meta
    if hasattr(order, "_sa_instance_state"):
        flag_modified(order, "metadata_")
    return {
        "order_id": order.id,
        "user_id": order.user_id,
        "amount_rub": order.amount_rub,
        "mismatch": str(reason),
    }


def _auto_purchase_signature(ap: dict | None) -> tuple | None:
    if not isinstance(ap, dict):
        return None
    return (
        ap.get("service_type"),
        ap.get("operation"),
        ap.get("device_limit"),
        ap.get("duration_days"),
        ap.get("gb"),
        bool(ap.get("use_balance", True)),
    )


class OrderService:
    @staticmethod
    async def acquire_user_account_lock(
        session: AsyncSession, user_id: int
    ) -> None:
        """Acquire canonical per-user advisory lock (-user_id) before any row locks."""
        await acquire_user_account_lock(session, user_id)

    @staticmethod
    async def _load_settlement_user(
        session: AsyncSession, user_id: int
    ) -> User | None:
        """Authoritative user read with canonical advisory + row lock for the settlement boundary."""
        await acquire_user_account_lock(session, user_id)
        return await session.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def _apply_effective_discount(
        session: AsyncSession,
        user_id: int,
        base_cost: Decimal,
        *,
        allow_welcome: bool = True,
        promo_ref_time: datetime | None = None,
        promo_snapshot: dict | None = None,
    ) -> tuple[Decimal, Decimal, str | None, int, str]:
        if isinstance(promo_snapshot, dict):
            try:
                raw_pct = int(promo_snapshot.get("percent") or 0)
            except (TypeError, ValueError):
                raw_pct = 0
            promo_pct = raw_pct if promo_snapshot.get("active") else 0
            promo_label = str(promo_snapshot.get("label") or "")
        else:
            promo_cfg = await load_promo_discount_config(session, now=promo_ref_time)
            promo_pct = int(promo_cfg["percent"]) if promo_cfg.get("active") else 0
            promo_label = str(promo_cfg.get("label") or "")
        welcome_pct = (
            int(REFERRAL_WELCOME_DISCOUNT_PERCENT * 100)
            if allow_welcome and await is_eligible_for_referral_first_discount(session, user_id)
            else 0
        )
        return calculate_effective_discount(
            base_cost,
            promo_pct=promo_pct,
            promo_label=promo_label,
            welcome_pct=welcome_pct,
        )

    @staticmethod
    async def _prepare_service_purchase(
        session: AsyncSession,
        *,
        user_id: int,
        service_type: str,
        device_limit: int | None = None,
        duration_days: int | None = None,
        gb: int | None = None,
        operation: str | None = None,
        allow_early_downgrade: bool = False,
        promo_ref_time: datetime | None = None,
        promo_snapshot: dict | None = None,
    ) -> dict:
        """Validate and compute authoritative price/parameters for a Standard or WI order."""
        order_meta: dict = {}
        traffic_bytes = 0
        final_duration = 0
        final_devices = device_limit
        description = texts.CHECKOUT_DESCRIPTION_DEFAULT

        eff_promo_snapshot: dict
        if isinstance(promo_snapshot, dict):
            try:
                snap_pct = int(promo_snapshot.get("percent") or 0)
            except (TypeError, ValueError):
                snap_pct = 0
            snap_active = bool(promo_snapshot.get("active") and snap_pct > 0)
            eff_promo_snapshot = {
                "active": snap_active,
                "percent": snap_pct if snap_active else 0,
                "label": str(promo_snapshot.get("label") or ""),
            }
        else:
            promo_cfg = await load_promo_discount_config(session, now=promo_ref_time)
            snap_active = bool(promo_cfg.get("active"))
            eff_promo_snapshot = {
                "active": snap_active,
                "percent": int(promo_cfg["percent"]) if snap_active else 0,
                "label": str(promo_cfg.get("label") or ""),
            }

        if service_type == "standard":
            d_limit = int(device_limit or STANDARD_MIN_DEVICES)
            d_days = int(duration_days or 30)
            quote = await OrderService.quote_standard_change(
                session,
                user_id,
                d_limit,
                d_days,
                operation=operation,
                allow_early_downgrade=allow_early_downgrade,
                promo_ref_time=promo_ref_time,
                promo_snapshot=eff_promo_snapshot,
            )
            if quote["operation"] == "downgrade":
                raise ValueError("Use schedule_standard_downgrade for device downgrade")
            if quote["operation"] in ("renew", "upgrade") and quote.get("blocked_reason"):
                raise ValueError(quote["blocked_reason"])
            total_cost = Decimal(quote["due_rub"])
            final_devices = d_limit
            final_duration = 0 if quote["operation"] == "upgrade" else d_days
            order_meta["operation"] = quote["operation"]
            if allow_early_downgrade:
                order_meta["apply_pending_downgrade"] = True
            if quote.get("discount_rub"):
                disc_src = quote.get("discount_source")
                if disc_src == "promo":
                    order_meta["promo_discount_pct"] = int(quote.get("discount_pct") or 0)
                    order_meta["promo_discount_label"] = str(quote.get("discount_label") or "")
                else:
                    order_meta["is_referral_discount"] = True
                order_meta["discount_rub"] = quote["discount_rub"]
                order_meta["original_price_rub"] = quote["original_price_rub"]
            if quote["operation"] == "upgrade":
                description = f"Увеличение устройств до {d_limit}"
            else:
                description = f"Доступ на {d_days} дн. ({d_limit} устр.)"

        elif service_type == "white_internet":
            from services.white_internet_service import WhiteInternetService

            wi_quote = await WhiteInternetService.prepare_checkout_quote(
                session,
                user_id,
                device_limit=device_limit,
                gb=gb,
                operation=operation,
                allow_early_downgrade=allow_early_downgrade,
            )
            op = wi_quote["op"]
            base_cost = Decimal(wi_quote["base_cost"])
            if op in ("purchase", "renew"):
                total_cost, discount, disc_src, disc_pct, disc_label = (
                    await OrderService._apply_effective_discount(
                        session,
                        user_id,
                        base_cost,
                        allow_welcome=bool(wi_quote["welcome_eligible"]),
                        promo_ref_time=promo_ref_time,
                        promo_snapshot=eff_promo_snapshot,
                    )
                )
                if discount > 0:
                    if disc_src == "promo":
                        order_meta["promo_discount_pct"] = disc_pct
                        order_meta["promo_discount_label"] = disc_label
                    else:
                        order_meta["is_referral_discount"] = True
                    order_meta["discount_rub"] = int(discount)
                    order_meta["original_price_rub"] = int(base_cost)
            else:
                total_cost = base_cost
            final_devices = wi_quote["final_devices"]
            final_duration = wi_quote["final_duration"]
            traffic_bytes = wi_quote["traffic_bytes"]
            description = wi_quote["description"]
            order_meta["operation"] = op
        else:
            raise ValueError(f"Unsupported service_type: {service_type}")

        has_capacity = await has_available_service_capacity(session, service_type)
        if not has_capacity:
            raise ServiceUnavailableError(
                "Идут технические работы, сейчас оформление недоступно. "
                "Попробуйте позже или напишите в поддержку."
            )

        return {
            "total_cost": total_cost,
            "final_devices": final_devices,
            "final_duration": final_duration,
            "traffic_bytes": traffic_bytes,
            "description": description,
            "order_meta": order_meta,
            "promo_snapshot": eff_promo_snapshot,
        }

    @staticmethod
    async def _execute_wallet_purchase(
        session: AsyncSession,
        *,
        user: User,
        service_type: str,
        total_cost: Decimal,
        duration_days: int,
        traffic_bytes: int,
        device_limit: int | None,
        description: str,
        order_meta: dict,
        idempotency_key: str | None = None,
        use_bonus: bool = True,
    ) -> tuple[Order, Decimal]:
        """Atomically create paid wallet Order, debit balance (FIFO or real-only), and fulfill inside caller's savepoint."""
        bal = await get_account_balance(
            session, user_id=user.id, for_update=False, locked_user=user
        )
        if bal.debt > 0:
            raise AccountDebtBlockedError(
                "На счёте есть долг. Пополните баланс или напишите в поддержку."
            )
        if use_bonus:
            if bal.available < total_cost:
                raise InsufficientAccountBalanceError("insufficient_available_balance")
            charged_bonus = min(bal.bonus_available, total_cost)
        else:
            if bal.real_available < total_cost:
                raise InsufficientAccountBalanceError("insufficient_real_balance")
            charged_bonus = Decimal(0)
        meta = dict(order_meta)
        meta["charged_bonus"] = int(charged_bonus)

        order = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            service_type=service_type,
            amount_rub=total_cost,
            duration_days=duration_days,
            traffic_bytes=traffic_bytes,
            device_limit=device_limit,
            payment_method="wallet",
            idempotency_key=idempotency_key,
            status="paid",
            description=description,
            paid_at=now_utc(),
            metadata_=meta,
        )
        session.add(order)
        await session.flush()

        if total_cost > 0:
            await create_order_debit(
                session,
                user_id=user.id,
                amount_rub=total_cost,
                order_id=order.id,
                metadata={"description": description},
                locked_user=user,
                use_bonus=use_bonus,
            )

        await FulfillmentService.fulfill_order(session, order)
        await session.flush()
        return order, charged_bonus

    @staticmethod
    async def _settle_benefits(
        session: AsyncSession,
        order: Order,
        *,
        settlement_user: User | None = None,
    ) -> None:
        """Credit wallet / grant referral bonus / execute savepoint auto-purchase."""
        mark_notify_pending(order)

        if order.service_type == "topup":
            await create_order_credit(
                session,
                user_id=order.user_id,
                amount_rub=order.amount_rub,
                order_id=order.id,
                metadata={"source": f"{order.payment_method}_topup"},
            )

            from services.referral_bonus import grant_referral_bonus_for_topup

            grant_result = await grant_referral_bonus_for_topup(
                session,
                purchaser_user_id=order.user_id,
                order_id=str(order.id),
                topup_amount=order.amount_rub,
            )
            if (
                grant_result.referrer_bonus > 0
                and grant_result.referrer_user_id is not None
            ):
                referrer_meta = dict(order.metadata_ or {})
                referrer_meta["referrer_notify_pending"] = {
                    "user_id": grant_result.referrer_user_id,
                    "telegram_id": grant_result.referrer_telegram_id,
                    "bonus": str(grant_result.referrer_bonus),
                    "bonus_rate_pct": grant_result.bonus_rate_pct,
                    "tier_upgraded": grant_result.tier_upgraded,
                    "new_tier_name": grant_result.new_tier_name,
                    "new_rate_pct": grant_result.new_rate_pct,
                }
                order.metadata_ = referrer_meta
                if hasattr(order, "_sa_instance_state"):
                    flag_modified(order, "metadata_")

            # Step 2: Optional auto-purchase inside isolated savepoint
            meta = dict(order.metadata_ or {})
            ap = meta.get("auto_purchase")
            if isinstance(ap, dict) and not meta.get("auto_purchase_status"):
                await OrderService._run_auto_purchase(
                    session,
                    order,
                    ap,
                    settlement_user=settlement_user,
                )
            await session.flush()
            return

        logger.error(
            "Unexpected non-topup order %s (%s) in _settle_benefits; flagging manual review",
            order.id,
            order.service_type,
        )
        err_meta = dict(order.metadata_ or {})
        err_meta["requires_manual_review"] = True
        order.metadata_ = err_meta
        if hasattr(order, "_sa_instance_state"):
            flag_modified(order, "metadata_")
        await session.flush()

    @staticmethod
    async def _run_auto_purchase(
        session: AsyncSession,
        topup_order: Order,
        ap: dict,
        *,
        settlement_user: User | None = None,
    ) -> None:
        """Execute auto-purchase attached to a settled topup order inside a savepoint.

        If balance is insufficient or fulfillment fails, the savepoint rolls back cleanly
        and the user's topup remains safely credited on their real balance.
        """
        meta = dict(topup_order.metadata_ or {})
        user = settlement_user or await session.get(
            User, topup_order.user_id, with_for_update=True
        )
        if user is None:
            meta["auto_purchase_status"] = "failed"
            meta["auto_purchase_error"] = "Пользователь не найден"
            topup_order.metadata_ = meta
            if hasattr(topup_order, "_sa_instance_state"):
                flag_modified(topup_order, "metadata_")
            return

        if getattr(user, "financial_hold", False):
            meta["auto_purchase_status"] = "failed"
            meta["auto_purchase_error"] = (
                "Профиль на проверке — оформите тариф после снятия ограничения."
            )
            topup_order.metadata_ = meta
            if hasattr(topup_order, "_sa_instance_state"):
                flag_modified(topup_order, "metadata_")
            return

        try:
            raw_promo_snapshot = ap.get("promo_snapshot")
            ap_promo_snapshot = (
                raw_promo_snapshot if isinstance(raw_promo_snapshot, dict) else None
            )
            async with savepoint(session):
                prepared = await OrderService._prepare_service_purchase(
                    session,
                    user_id=user.id,
                    service_type=str(ap.get("service_type") or ""),
                    device_limit=ap.get("device_limit"),
                    duration_days=ap.get("duration_days"),
                    gb=ap.get("gb"),
                    operation=ap.get("operation"),
                    promo_ref_time=getattr(topup_order, "created_at", None),
                    promo_snapshot=ap_promo_snapshot,
                )
                child_meta = dict(prepared["order_meta"])
                child_meta["source_topup_order_id"] = str(topup_order.id)

                child_order, _charged_bonus = await OrderService._execute_wallet_purchase(
                    session,
                    user=user,
                    service_type=str(ap["service_type"]),
                    total_cost=prepared["total_cost"],
                    duration_days=prepared["final_duration"],
                    traffic_bytes=prepared["traffic_bytes"],
                    device_limit=prepared["final_devices"],
                    description=prepared["description"],
                    order_meta=child_meta,
                    use_bonus=bool(ap.get("use_balance", True)),
                )
        except InsufficientAccountBalanceError:
            logger.info(
                "Auto-purchase skipped for topup order %s (user %s): insufficient balance after credit",
                topup_order.id,
                topup_order.user_id,
            )
            meta["auto_purchase_status"] = "insufficient_balance"
            meta["auto_purchase_error"] = (
                "На счёте не хватило средств для автооформления. Оформите тариф вручную с баланса."
            )
            topup_order.metadata_ = meta
            if hasattr(topup_order, "_sa_instance_state"):
                flag_modified(topup_order, "metadata_")
            return
        except (
            FulfillmentFailedError,
            AccountDebtBlockedError,
            FinancialHoldBlockedError,
            ServiceUnavailableError,
            ValueError,
        ) as exc:
            logger.warning(
                "Auto-purchase failed for topup order %s (user %s): %s (savepoint rolled back, funds on balance)",
                topup_order.id,
                topup_order.user_id,
                exc,
            )
            raw_err = str(exc).strip()
            safe_fallback = (
                "Не удалось сразу активировать подписку. Попробуйте оформить её с баланса."
            )
            if (
                not raw_err
                or raw_err.startswith(
                    (
                        "Unsupported ",
                        "Use schedule_",
                        "device_limit must be",
                        "duration_days must be",
                    )
                )
                or "missing mandatory" in raw_err
                or "must be " in raw_err
            ):
                safe_err = safe_fallback
            else:
                safe_err = raw_err
            meta["auto_purchase_status"] = "failed"
            meta["auto_purchase_error"] = safe_err
            topup_order.metadata_ = meta
            if hasattr(topup_order, "_sa_instance_state"):
                flag_modified(topup_order, "metadata_")
            return
        except Exception as exc:
            logger.exception(
                "Unexpected auto-purchase error for topup order %s (user %s): %s",
                topup_order.id,
                topup_order.user_id,
                exc,
            )
            meta["auto_purchase_status"] = "failed"
            meta["auto_purchase_error"] = (
                "Не удалось сразу активировать подписку. Попробуйте оформить её с баланса."
            )
            topup_order.metadata_ = meta
            if hasattr(topup_order, "_sa_instance_state"):
                flag_modified(topup_order, "metadata_")
            return

        meta["auto_purchase_status"] = "completed"
        meta["purchase_order_id"] = str(child_order.id)
        meta["auto_purchase_summary"] = {
            "service_type": child_order.service_type,
            "operation": (child_order.metadata_ or {}).get("operation"),
            "device_limit": child_order.device_limit,
            "duration_days": child_order.duration_days,
            "traffic_bytes": child_order.traffic_bytes or 0,
            "charged_rub": int(child_order.amount_rub),
        }
        topup_order.metadata_ = meta
        if hasattr(topup_order, "_sa_instance_state"):
            flag_modified(topup_order, "metadata_")
        logger.info(
            "Auto-purchase completed for topup order %s -> wallet order %s (user %s)",
            topup_order.id,
            child_order.id,
            topup_order.user_id,
        )

    @staticmethod
    async def _find_recent_pending_yookassa_order(
        session: AsyncSession,
        *,
        user_id: int,
        amount_rub: Decimal,
        auto_purchase: dict | None,
        now=None,
    ) -> Order | None:
        now = now or now_utc()
        cutoff = now - timedelta(minutes=15)
        target_sig = _auto_purchase_signature(auto_purchase)
        recent_stmt = (
            select(Order)
            .where(
                Order.user_id == user_id,
                Order.service_type == "topup",
                Order.payment_method == "yookassa",
                Order.amount_rub == amount_rub,
                Order.status == "pending",
                Order.created_at >= cutoff,
                or_(Order.expires_at.is_(None), Order.expires_at > now),
            )
            .order_by(Order.created_at.desc())
            .limit(10)
        )
        for cand in (await session.execute(recent_stmt)).scalars().all():
            cand_meta = cand.metadata_ or {}
            cand_sig = _auto_purchase_signature(cand_meta.get("auto_purchase"))
            if cand_sig == target_sig and (
                cand.payment_url or not cand_meta.get("payment_creation_ambiguous")
            ):
                return cand
        return None

    @staticmethod
    async def _attach_yookassa_invoice(
        session: AsyncSession,
        *,
        user_id: int,
        order: Order,
        amount_rub: Decimal,
        description: str,
        return_url: str | None,
        bot_username: str | None,
        log_label: str,
    ) -> Order:
        """Create external YooKassa invoice outside locks and bind payment URL onto pending Order."""
        order_id = order.id
        if hasattr(session, "commit"):
            await session.commit()

        gateway = get_payment_gateway("yookassa")
        try:
            invoice = await gateway.create_payment_url(
                order_id=str(order_id),
                amount_rub=amount_rub,
                description=description,
                return_url=return_url,
                bot_username=bot_username,
            )
            await acquire_user_account_lock(session, user_id)
            locked_order = await session.scalar(
                select(Order).where(Order.id == order_id).with_for_update()
            )
            target_order = locked_order if locked_order is not None else order
            target_meta = dict(target_order.metadata_ or {})
            can_restore = (
                target_order.status == OrderStatus.CANCELED
                and target_meta.get("cancellation_reason") == "gateway_create_failed"
            )
            if target_order.status == OrderStatus.PENDING or can_restore:
                if can_restore:
                    target_order.status = OrderStatus.PENDING
                    target_meta.pop("cancellation_reason", None)
                    target_meta.pop("canceled_at", None)
                    target_meta.pop("gateway_canceled", None)
                    target_order.metadata_ = target_meta
                    if hasattr(target_order, "_sa_instance_state"):
                        flag_modified(target_order, "metadata_")
                target_order.external_id = invoice.external_id
                target_order.payment_url = invoice.payment_url
                if getattr(invoice, "expires_at", None) is not None:
                    target_order.expires_at = invoice.expires_at
                await session.flush()
                if hasattr(session, "commit"):
                    await session.commit()
            return target_order
        except PaymentCreationAmbiguousError:
            await acquire_user_account_lock(session, user_id)
            locked_order = await session.scalar(
                select(Order).where(Order.id == order_id).with_for_update()
            )
            target_order = locked_order if locked_order is not None else order
            if target_order.status == OrderStatus.PENDING:
                held_meta = dict(target_order.metadata_ or {})
                held_meta["payment_creation_ambiguous"] = True
                target_order.metadata_ = held_meta
                if hasattr(target_order, "_sa_instance_state"):
                    flag_modified(target_order, "metadata_")
                await session.flush()
                if hasattr(session, "commit"):
                    await session.commit()
            raise
        except Exception as exc:
            logger.exception(
                "Gateway failed to create payment for %s order %s: %s",
                log_label,
                order_id,
                exc,
            )
            try:
                await acquire_user_account_lock(session, user_id)
                locked_order = await session.scalar(
                    select(Order).where(Order.id == order_id).with_for_update()
                )
                target_order = locked_order if locked_order is not None else order
                if target_order.status == OrderStatus.PENDING and not target_order.payment_url:
                    OrderService.mark_order_canceled(
                        target_order, reason="gateway_create_failed"
                    )
                    await session.flush()
                    if hasattr(session, "commit"):
                        await session.commit()
            except Exception:
                logger.exception(
                    "Failed to clean up %s order %s after gateway create failure",
                    log_label,
                    order_id,
                )
            raise

    @staticmethod
    async def _create_yookassa_topup_order(
        session: AsyncSession,
        *,
        user_id: int,
        amount_rub: Decimal,
        description: str,
        return_url: str | None = None,
        metadata: dict | None = None,
        bot_username: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[Order, bool]:
        """Create (or deduplicate) an external YooKassa topup order with ZERO balance reserves."""
        order_meta: dict = dict(metadata) if metadata else {}
        order_meta["operation"] = "topup"
        auto_purchase = order_meta.get("auto_purchase")

        now = now_utc()
        cand = await OrderService._find_recent_pending_yookassa_order(
            session,
            user_id=user_id,
            amount_rub=amount_rub,
            auto_purchase=auto_purchase,
            now=now,
        )
        if cand is not None:
            if cand.payment_url:
                return cand, False
            target_order = await OrderService._attach_yookassa_invoice(
                session,
                user_id=user_id,
                order=cand,
                amount_rub=cand.amount_rub,
                description=cand.description or description,
                return_url=return_url,
                bot_username=bot_username,
                log_label="deduplicated",
            )
            return target_order, False

        # Gentle rate-limit without canceling existing valid payment tabs
        recent_pending_count = int(
            await session.scalar(
                select(func.count(Order.id)).where(
                    Order.user_id == user_id,
                    Order.payment_method == "yookassa",
                    Order.status == "pending",
                    Order.created_at >= now - timedelta(minutes=10),
                )
            )
            or 0
        )
        if recent_pending_count >= _MAX_PENDING_CREATIONS_10M:
            raise ValueError(
                "Слишком много незавершённых платежей подряд. Подождите несколько минут."
            )

        order = Order(
            id=uuid.uuid4(),
            user_id=user_id,
            service_type="topup",
            amount_rub=amount_rub,
            duration_days=0,
            traffic_bytes=0,
            device_limit=None,
            payment_method="yookassa",
            idempotency_key=idempotency_key,
            status="pending",
            description=description,
            metadata_=order_meta,
            expires_at=now + timedelta(minutes=_DEFAULT_PAYMENT_EXPIRY_MINUTES),
        )
        session.add(order)
        await session.flush()

        target_order = await OrderService._attach_yookassa_invoice(
            session,
            user_id=user_id,
            order=order,
            amount_rub=order.amount_rub,
            description=description,
            return_url=return_url,
            bot_username=bot_username,
            log_label="new",
        )
        return target_order, True

    _LOCAL_CANCEL_REASONS = frozenset({
        "order_expired_24h",
        "ambiguous_creation_timeout",
        "gateway_create_failed",
    })

    @staticmethod
    def is_gateway_canceled(order_meta: dict | None) -> bool:
        """Return True if an order was canceled by the payment gateway (including raw YooKassa reasons)."""
        if not isinstance(order_meta, dict):
            return False
        if order_meta.get("gateway_canceled"):
            return True
        reason = order_meta.get("cancellation_reason")
        if not reason:
            return False
        if reason == "gateway_canceled":
            return True
        return reason not in OrderService._LOCAL_CANCEL_REASONS

    @staticmethod
    def mark_order_canceled(
        order: Order,
        reason: str = "gateway_canceled",
        *,
        gateway_reason: str | None = None,
    ) -> None:
        """Mark order canceled and record cancellation reason to prevent invalid revival."""
        order_meta = dict(order.metadata_ or {})
        is_gw = (
            reason == "gateway_canceled"
            or bool(gateway_reason)
            or (reason not in OrderService._LOCAL_CANCEL_REASONS)
        )
        if order.status == "pending":
            order.status = "canceled"
            order_meta.setdefault("cancellation_reason", reason)
            if is_gw:
                order_meta["gateway_canceled"] = True
            if gateway_reason:
                order_meta["gateway_cancellation_reason"] = str(gateway_reason)
            order.metadata_ = order_meta
        elif order.status == "canceled":
            changed = False
            if "cancellation_reason" not in order_meta:
                order_meta["cancellation_reason"] = reason
                changed = True
            if is_gw and not order_meta.get("gateway_canceled"):
                order_meta["gateway_canceled"] = True
                changed = True
            if gateway_reason and "gateway_cancellation_reason" not in order_meta:
                order_meta["gateway_cancellation_reason"] = str(gateway_reason)
                changed = True
            if changed:
                order.metadata_ = order_meta

    @staticmethod
    async def mark_order_paid(
        session: AsyncSession,
        order_id: uuid.UUID | str,
        *,
        external_id: str | None = None,
        paid_amount_rub: Decimal | None = None,
    ) -> Order | None:
        """Idempotent, atomic order settlement with canonical advisory + row-level locking."""
        order, _newly_paid = await OrderService._mark_order_paid_with_flag(
            session,
            order_id,
            external_id=external_id,
            paid_amount_rub=paid_amount_rub,
        )
        return order

    @staticmethod
    async def _mark_order_paid_with_flag(
        session: AsyncSession,
        order_id: uuid.UUID | str,
        *,
        external_id: str | None = None,
        paid_amount_rub: Decimal | None = None,
    ) -> tuple[Order | None, bool]:
        """Settle order idempotently and return ``(order_or_none, newly_paid)``."""
        order_uuid = (
            uuid.UUID(str(order_id))
            if not isinstance(order_id, uuid.UUID)
            else order_id
        )
        owner_id = await session.scalar(
            select(Order.user_id).where(Order.id == order_uuid)
        )
        settlement_user: User | None = None
        if owner_id is not None:
            settlement_user = await OrderService._load_settlement_user(
                session, owner_id
            )
        order = await session.scalar(
            select(Order)
            .where(Order.id == order_uuid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not order:
            logger.warning("mark_order_paid: Order %s not found", order_id)
            return None, False

        if order.status == "paid":
            return order, False

        if order.status in ("refunded", "partially_refunded"):
            logger.warning("Cannot mark %s order %s as paid", order.status, order.id)
            return order, False

        if order.status == "canceled":
            order_meta = dict(order.metadata_ or {})
            if order_meta.get("refund_received_on_canceled"):
                logger.warning(
                    "Cannot settle canceled order %s: refund was already received",
                    order.id,
                )
                order_meta["requires_manual_review"] = True
                order_meta["late_payment_after_refund_on_canceled"] = (
                    str(external_id) if external_id else True
                )
                order.metadata_ = order_meta
                await session.flush()
                return order, False
            if OrderService.is_gateway_canceled(order_meta):
                logger.warning(
                    "Cannot mark order %s paid: order was canceled by payment gateway (reason=%s)",
                    order.id,
                    order_meta.get("cancellation_reason"),
                )
                order_meta["requires_manual_review"] = True
                order_meta["late_payment_attempt_rejected"] = (
                    str(external_id) if external_id else True
                )
                order.metadata_ = order_meta
                await session.flush()
                return None, False
            logger.info(
                "Settling locally expired order %s on valid payment received", order.id
            )

        if external_id and order.external_id != external_id:
            colliding_order_id = None
            if hasattr(session, "scalar"):
                colliding_order_id = await session.scalar(
                    select(Order.id)
                    .where(Order.external_id == external_id, Order.id != order.id)
                    .limit(1)
                )
            if colliding_order_id is not None:
                logger.error(
                    "Order %s external_id collision with order %s for external_id=%s",
                    order.id,
                    colliding_order_id,
                    external_id,
                )
                order_meta = dict(order.metadata_ or {})
                order_meta["requires_manual_review"] = True
                order_meta["payment_id_mismatch"] = (
                    f"external_id {external_id} already bound to order {colliding_order_id}"
                )
                order.metadata_ = order_meta
                if hasattr(order, "_sa_instance_state"):
                    flag_modified(order, "metadata_")
                await session.flush()
                return order, False
            order.external_id = external_id

        if paid_amount_rub is not None and paid_amount_rub < order.amount_rub:
            logger.error(
                "Order %s underpaid: expected %s, got %s",
                order.id,
                order.amount_rub,
                paid_amount_rub,
            )
            order_meta = dict(order.metadata_ or {})
            order_meta["underpaid"] = True
            order_meta["underpaid_expected"] = str(order.amount_rub)
            order_meta["underpaid_received"] = str(paid_amount_rub)
            order_meta["requires_manual_review"] = True
            order_meta["manual_review_reason"] = "underpayment"
            order_meta["payment_amount_mismatch"] = (
                f"Underpaid: expected {order.amount_rub} RUB, received {paid_amount_rub} RUB"
            )
            order.metadata_ = order_meta
            await session.flush()
            return order, False

        if paid_amount_rub is not None and paid_amount_rub > order.amount_rub:
            logger.warning(
                "Order %s overpaid: expected %s, got %s; settling expected amount and flagging manual review",
                order.id,
                order.amount_rub,
                paid_amount_rub,
            )
            order_meta = dict(order.metadata_ or {})
            order_meta["overpaid"] = True
            order_meta["overpaid_expected"] = str(order.amount_rub)
            order_meta["overpaid_received"] = str(paid_amount_rub)
            order_meta["requires_manual_review"] = True
            order_meta["manual_review_reason"] = "overpayment"
            order_meta["payment_amount_mismatch"] = (
                f"Overpaid: expected {order.amount_rub} RUB, received {paid_amount_rub} RUB"
            )
            order.metadata_ = order_meta
            if hasattr(order, "_sa_instance_state"):
                flag_modified(order, "metadata_")

        order.status = "paid"
        order.paid_at = now_utc()
        if settlement_user is not None:
            settlement_user.last_payment_at = order.paid_at

        await OrderService._settle_benefits(
            session, order, settlement_user=settlement_user
        )
        logger.info("Order %s marked paid and settled successfully", order.id)
        return order, True

    @staticmethod
    async def quote_standard_change(
        session: AsyncSession,
        user_id: int,
        target_device_limit: int,
        target_duration_days: int = 30,
        *,
        operation: str | None = None,
        allow_early_downgrade: bool = False,
        promo_ref_time: datetime | None = None,
        promo_snapshot: dict | None = None,
    ) -> dict:
        """Calculate quote for Standard purchase, renewal, mid-term upgrade, or deferred downgrade."""
        if (
            target_device_limit < STANDARD_MIN_DEVICES
            or target_device_limit > STANDARD_MAX_DEVICES
        ):
            raise ValueError(
                f"device_limit must be {STANDARD_MIN_DEVICES}..{STANDARD_MAX_DEVICES}"
            )
        if target_duration_days not in STANDARD_PLANS:
            raise ValueError(f"duration_days must be one of {sorted(STANDARD_PLANS)}")

        from database.repositories import vless_subscription_repo

        vless_sub = await vless_subscription_repo.get_subscription_by_user_id(
            session, user_id
        )
        now = now_utc()
        sub_end = getattr(vless_sub, "expires_at", None) if vless_sub else None
        current_limit = (getattr(vless_sub, "device_limit", 0) or 0) if vless_sub else 0
        pending_limit = (
            getattr(vless_sub, "pending_device_limit", None) if vless_sub else None
        )
        pending_from = getattr(vless_sub, "pending_from", None) if vless_sub else None
        user_obj = await session.get(User, user_id)
        if user_obj is not None:
            from services.subscription import SubscriptionService

            slot_usage = await SubscriptionService.get_device_slot_usage(
                session, user_obj, vless_sub=vless_sub, now=now
            )
            active_hwid_count = int(slot_usage["total_devices"])
            std_assigned_count = int(slot_usage["std_assigned_count"])
        else:
            slot_usage = None
            active_hwid_count = await count_active_user_devices(session, user_id)
            std_assigned_count = active_hwid_count

        is_strictly_active = bool(
            sub_end is not None and sub_end > now and current_limit > 0
        )
        is_in_grace = bool(
            sub_end is not None
            and current_limit > 0
            and sub_end <= now
            and (now - sub_end) <= timedelta(hours=VPN_ACCESS_GRACE_HOURS)
        )
        is_active = is_strictly_active or is_in_grace
        is_grace_autorenew = bool(
            operation == "renew"
            and sub_end is not None
            and current_limit > 0
            and (
                target_device_limit == current_limit
                or (allow_early_downgrade and target_device_limit <= current_limit)
            )
            and (sub_end > now or (now - sub_end) <= timedelta(hours=24))
        )

        if not is_active and not is_grace_autorenew:
            base_price = Decimal(
                calculate_standard_price(
                    target_device_limit, target_duration_days, now=promo_ref_time
                )
            )
            due, discount, disc_src, disc_pct, disc_label = (
                await OrderService._apply_effective_discount(
                    session,
                    user_id,
                    base_price,
                    allow_welcome=True,
                    promo_ref_time=promo_ref_time,
                    promo_snapshot=promo_snapshot,
                )
            )
            projected_end = now + timedelta(days=target_duration_days)
            return {
                "operation": "purchase",
                "due_rub": int(due),
                "original_price_rub": int(base_price),
                "discount_rub": int(discount),
                "discount_source": disc_src,
                "discount_pct": disc_pct,
                "discount_label": disc_label,
                "bonus_credit_rub": 0,
                "days_left": 0,
                "in_grace": False,
                "can_downgrade": False,
                "blocked_reason": None,
                "blocked_by_devices": False,
                "pending_device_limit": pending_limit,
                "pending_from": pending_from.isoformat() if pending_from else None,
                "projected_expires_at": projected_end.isoformat(),
                "active_hwid_count": active_hwid_count,
                "std_assigned_count": std_assigned_count,
            }

        is_renew_op = (
            target_device_limit == current_limit
            or (is_in_grace and operation == "renew")
            or (allow_early_downgrade and operation == "renew" and target_device_limit <= current_limit)
        )
        if is_renew_op:
            blocked_by_devices = False
            renew_blocked_reason: str | None = None
            if (
                is_in_grace
                and target_device_limit < current_limit
                and not allow_early_downgrade
            ):
                if getattr(user_obj, "financial_hold", False):
                    renew_blocked_reason = (
                        "Профиль на проверке, оплата временно недоступна. Напишите в поддержку."
                    )
                elif slot_usage is not None:
                    from services.subscription import SubscriptionService

                    fits, limit_reason = SubscriptionService.check_standard_limit_fits(
                        slot_usage, target_device_limit
                    )
                    if not fits:
                        renew_blocked_reason = limit_reason
                        blocked_by_devices = True
                elif active_hwid_count > target_device_limit:
                    renew_blocked_reason = (
                        f"Активных устройств ({active_hwid_count}) больше нового лимита ({target_device_limit}). "
                        "Удалите лишние устройства."
                    )
                    blocked_by_devices = True

            base_due = Decimal(
                calculate_standard_price(
                    target_device_limit, target_duration_days, now=promo_ref_time
                )
            )
            due, discount, disc_src, disc_pct, disc_label = (
                await OrderService._apply_effective_discount(
                    session,
                    user_id,
                    base_due,
                    allow_welcome=True,
                    promo_ref_time=promo_ref_time,
                    promo_snapshot=promo_snapshot,
                )
            )
            max_expiry = now + timedelta(days=STANDARD_MAX_EXPIRY_DAYS)
            base_end = max(sub_end, now) if sub_end else now
            projected_end = base_end + timedelta(days=target_duration_days)
            horizon_exceeded = not is_permanent_subscription(sub_end) and (
                projected_end > max_expiry
            )
            if renew_blocked_reason is None and is_permanent_subscription(sub_end):
                renew_blocked_reason = (
                    "У вас уже бессрочная подписка — продление не требуется."
                )
            elif renew_blocked_reason is None and horizon_exceeded:
                renew_blocked_reason = (
                    f"Максимальный срок продления — {STANDARD_MAX_EXPIRY_DAYS} дн. вперёд."
                )
            return {
                "operation": "renew",
                "due_rub": int(due),
                "original_price_rub": int(base_due),
                "discount_rub": int(discount),
                "discount_source": disc_src,
                "discount_pct": disc_pct,
                "discount_label": disc_label,
                "bonus_credit_rub": 0,
                "days_left": max(
                    0, math.ceil((sub_end - now).total_seconds() / 86400.0)
                ),
                "in_grace": is_in_grace,
                "can_downgrade": False,
                "blocked_reason": renew_blocked_reason,
                "blocked_by_devices": blocked_by_devices,
                "pending_device_limit": pending_limit,
                "pending_from": pending_from.isoformat() if pending_from else None,
                "projected_expires_at": (
                    None
                    if is_permanent_subscription(sub_end)
                    else projected_end.isoformat()
                ),
                "active_hwid_count": active_hwid_count,
                "std_assigned_count": std_assigned_count,
            }

        if target_device_limit > current_limit:
            if is_in_grace:
                return {
                    "operation": "upgrade",
                    "due_rub": 0,
                    "original_price_rub": 0,
                    "discount_rub": 0,
                    "bonus_credit_rub": 0,
                    "days_left": 0,
                    "in_grace": True,
                    "can_downgrade": False,
                    "blocked_reason": (
                        "Срок действия подписки завершается (льготный период). "
                        "Продлите подписку с нужным числом устройств."
                    ),
                    "blocked_by_devices": False,
                    "pending_device_limit": pending_limit,
                    "pending_from": pending_from.isoformat() if pending_from else None,
                    "projected_expires_at": sub_end.isoformat() if sub_end else None,
                    "active_hwid_count": active_hwid_count,
                    "std_assigned_count": std_assigned_count,
                }
            raw_days = max(1, math.ceil((sub_end - now).total_seconds() / 86400.0))
            days_left = (
                min(raw_days, 365) if is_permanent_subscription(sub_end) else raw_days
            )
            due_rub = calculate_standard_upgrade_price(
                current_limit, target_device_limit, days_left, now=promo_ref_time
            )
            return {
                "operation": "upgrade",
                "due_rub": int(due_rub),
                "original_price_rub": int(due_rub),
                "discount_rub": 0,
                "bonus_credit_rub": 0,
                "days_left": days_left,
                "in_grace": False,
                "can_downgrade": False,
                "blocked_reason": None,
                "blocked_by_devices": False,
                "pending_device_limit": pending_limit,
                "pending_from": pending_from.isoformat() if pending_from else None,
                "projected_expires_at": sub_end.isoformat() if sub_end else None,
                "active_hwid_count": active_hwid_count,
                "std_assigned_count": std_assigned_count,
            }

        # Deferred downgrade: target_device_limit < current_limit (applies at period end, zero cashback)
        is_perm = is_permanent_subscription(sub_end)
        full_days_left = (
            0 if is_perm else max(0, int((sub_end - now).total_seconds() // 86400))
        )
        blocked_reason: str | None = None
        if is_perm:
            blocked_reason = (
                "Для бессрочной подписки снижение лимита доступно через поддержку."
            )
        elif is_in_grace:
            blocked_reason = (
                "Срок действия подписки завершается. Продлите подписку с нужным числом устройств."
            )

        return {
            "operation": "downgrade",
            "due_rub": 0,
            "original_price_rub": 0,
            "discount_rub": 0,
            "bonus_credit_rub": 0,
            "days_left": full_days_left,
            "in_grace": is_in_grace,
            "can_downgrade": blocked_reason is None,
            "blocked_reason": blocked_reason,
            "blocked_by_devices": False,
            "pending_device_limit": pending_limit,
            "pending_from": sub_end.isoformat() if sub_end else None,
            "projected_expires_at": sub_end.isoformat() if sub_end else None,
            "active_hwid_count": active_hwid_count,
            "std_assigned_count": std_assigned_count,
        }

    @staticmethod
    async def schedule_standard_downgrade(
        session: AsyncSession,
        user_id: int,
        target_device_limit: int,
    ) -> dict:
        """Schedule deferred Standard device-limit downgrade at period end (identical to WI)."""
        user = await OrderService._load_settlement_user(session, user_id)
        if user is None:
            raise ValueError("User not found")

        quote = await OrderService.quote_standard_change(
            session, user_id, target_device_limit, target_duration_days=30
        )
        if quote["operation"] != "downgrade":
            raise ValueError("Новый лимит устройств должен быть меньше текущего")
        if not quote["can_downgrade"]:
            raise ValueError(quote["blocked_reason"] or "Снижение лимита недоступно")

        from database.repositories import vless_subscription_repo

        vless_sub = await vless_subscription_repo.get_or_create_subscription(
            session, user_id
        )
        if not vless_sub.expires_at:
            raise ValueError("Подписка не активна")

        vless_sub.pending_device_limit = int(target_device_limit)
        vless_sub.pending_from = vless_sub.expires_at
        await session.flush()

        date_str = vless_sub.pending_from.strftime("%d.%m.%Y")
        return {
            "ok": True,
            "pending_device_limit": vless_sub.pending_device_limit,
            "pending_from": vless_sub.pending_from.isoformat(),
            "message": f"Лимит устройств будет снижен до {vless_sub.pending_device_limit} с {date_str}.",
        }

    @staticmethod
    async def cancel_standard_downgrade(
        session: AsyncSession,
        user_id: int,
    ) -> dict:
        """Cancel a scheduled deferred Standard device-limit downgrade."""
        user = await OrderService._load_settlement_user(session, user_id)
        if user is None:
            raise ValueError("User not found")

        from database.repositories import vless_subscription_repo

        vless_sub = await vless_subscription_repo.get_subscription_by_user_id(
            session, user_id
        )
        if vless_sub is not None:
            vless_sub.pending_device_limit = None
            vless_sub.pending_from = None
            await session.flush()

        return {
            "ok": True,
            "message": "Отложенное снижение лимита отменено.",
        }

    @staticmethod
    def _format_idempotent_checkout_response(existing_order: Order) -> dict:
        if existing_order.status == OrderStatus.CANCELED or (
            existing_order.status == OrderStatus.PENDING
            and existing_order.payment_method != "wallet"
            and not existing_order.payment_url
        ):
            raise PaymentRetryRequiredError(
                "Предыдущая попытка оплаты не завершилась. Повторите оформление заказа."
            )
        meta = existing_order.metadata_ or {}
        if existing_order.payment_method == "wallet":
            return {
                "order_id": str(existing_order.id),
                "service_type": existing_order.service_type,
                "status": existing_order.status,
                "confirmation_url": None,
                "charged_balance": int(existing_order.amount_rub),
                "charged_bonus": int(meta.get("charged_bonus", 0)),
                "to_pay_rub": 0,
                "total_cost_rub": int(existing_order.amount_rub),
                "change_left_rub": 0,
                "auto_purchase_status": "completed",
                "idempotent": True,
            }
        ap = meta.get("auto_purchase") if isinstance(meta.get("auto_purchase"), dict) else None
        target_service = (
            str(ap.get("service_type")) if ap and ap.get("service_type") else existing_order.service_type
        )
        total_cost = int(
            ap.get("expected_price_rub", existing_order.amount_rub)
            if ap
            else existing_order.amount_rub
        )
        return {
            "order_id": str(existing_order.id),
            "service_type": existing_order.service_type,
            "target_service_type": target_service,
            "status": existing_order.status,
            "confirmation_url": existing_order.payment_url,
            "charged_balance": 0,
            "charged_bonus": 0,
            "to_pay_rub": int(existing_order.amount_rub),
            "total_cost_rub": total_cost,
            "change_left_rub": int(meta.get("change_left_rub", 0)),
            "idempotent": True,
        }

    @staticmethod
    async def checkout_order(
        session: AsyncSession,
        *,
        user_id: int,
        service_type: str,
        device_limit: int | None = None,
        duration_days: int | None = None,
        amount_rub: Decimal | int | None = None,
        gb: int | None = None,
        operation: str | None = None,
        use_balance: bool = True,
        return_url: str | None = None,
        bot_username: str | None = None,
        allow_early_downgrade: bool = False,
        idempotency_key: str | None = None,
    ) -> dict:
        """Unified checkout: 100% wallet in savepoint OR YooKassa topup (>=39 RUB) with auto_purchase."""
        user = await OrderService._load_settlement_user(session, user_id)
        clean_idem_key = (idempotency_key or "").strip()[:64] or None
        if clean_idem_key:
            existing_order = (
                await session.execute(
                    select(Order)
                    .where(
                        Order.user_id == user_id,
                        Order.idempotency_key == clean_idem_key,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if existing_order is not None:
                return OrderService._format_idempotent_checkout_response(existing_order)

        if user is None:
            raise ValueError("User not found")
        if getattr(user, "financial_hold", False):
            raise FinancialHoldBlockedError("Financial hold active on user")

        from database.repositories.system_settings_repo import get_system_setting

        maint_val = await get_system_setting(
            session, "payments_maintenance_enabled", "false"
        )
        if str(maint_val or "").strip().lower() in ("true", "1", "yes"):
            raise ServiceUnavailableError(
                "Идут техработы — оплата временно на паузе. Попробуйте через пару минут."
            )

        if service_type == "topup":
            if getattr(user, "topup_blocked", False):
                raise ValueError(texts.TOPUP_ERROR_BLOCKED)
            if amount_rub is None:
                raise ValueError("amount_rub is required for topup")
            total_cost = Decimal(int(amount_rub))
            if total_cost < MIN_TOPUP_RUB:
                raise ValueError(
                    f"Минимальная сумма пополнения: {int(MIN_TOPUP_RUB)} ₽"
                )
            order, _is_new = await OrderService._create_yookassa_topup_order(
                session,
                user_id=user_id,
                amount_rub=total_cost,
                description=texts.CHECKOUT_DESCRIPTION_DEFAULT,
                return_url=return_url,
                metadata={"operation": "topup"},
                bot_username=bot_username,
                idempotency_key=clean_idem_key,
            )
            return {
                "order_id": str(order.id),
                "service_type": "topup",
                "target_service_type": "topup",
                "status": order.status,
                "confirmation_url": order.payment_url,
                "charged_balance": 0,
                "charged_bonus": 0,
                "to_pay_rub": int(total_cost),
                "total_cost_rub": int(total_cost),
                "change_left_rub": 0,
            }

        prepared = await OrderService._prepare_service_purchase(
            session,
            user_id=user_id,
            service_type=service_type,
            device_limit=device_limit,
            duration_days=duration_days,
            gb=gb,
            operation=operation,
            allow_early_downgrade=allow_early_downgrade,
        )
        total_cost: Decimal = prepared["total_cost"]
        final_devices = prepared["final_devices"]
        final_duration = prepared["final_duration"]
        traffic_bytes = prepared["traffic_bytes"]
        description = prepared["description"]
        order_meta = prepared["order_meta"]

        bal = await get_account_balance(
            session, user_id=user_id, for_update=True, locked_user=user
        )
        if bal.debt > 0:
            raise AccountDebtBlockedError(
                "На счёте есть долг. Пополните баланс или напишите в поддержку."
            )

        # Branch A: 100% wallet checkout inside atomic savepoint
        if use_balance and bal.available >= total_cost:
            if clean_idem_key is None:
                recent_candidates = (
                    await session.execute(
                        select(Order)
                        .where(
                            Order.user_id == user_id,
                            Order.service_type == service_type,
                            Order.amount_rub == total_cost,
                            Order.duration_days == final_duration,
                            Order.traffic_bytes == traffic_bytes,
                            Order.device_limit == final_devices,
                            Order.payment_method == "wallet",
                            Order.status == "paid",
                            Order.paid_at >= now_utc() - timedelta(seconds=15),
                        )
                        .order_by(Order.paid_at.desc())
                    )
                ).scalars().all()
                target_op = order_meta.get("operation")
                recent_paid_order = next(
                    (
                        o
                        for o in recent_candidates
                        if (o.metadata_ or {}).get("operation") == target_op
                    ),
                    None,
                )
                if recent_paid_order is not None:
                    meta = recent_paid_order.metadata_ or {}
                    return {
                        "order_id": str(recent_paid_order.id),
                        "service_type": recent_paid_order.service_type,
                        "status": recent_paid_order.status,
                        "confirmation_url": None,
                        "charged_balance": int(recent_paid_order.amount_rub),
                        "charged_bonus": int(meta.get("charged_bonus", 0)),
                        "to_pay_rub": 0,
                        "total_cost_rub": int(recent_paid_order.amount_rub),
                        "change_left_rub": 0,
                        "auto_purchase_status": "completed",
                        "idempotent": True,
                    }

            try:
                async with savepoint(session):
                    order, charged_bonus = await OrderService._execute_wallet_purchase(
                        session,
                        user=user,
                        service_type=service_type,
                        total_cost=total_cost,
                        duration_days=final_duration,
                        traffic_bytes=traffic_bytes,
                        device_limit=final_devices,
                        description=description,
                        order_meta=order_meta,
                        idempotency_key=clean_idem_key,
                    )
            except IntegrityError:
                if clean_idem_key:
                    existing = (
                        await session.execute(
                            select(Order).where(
                                Order.user_id == user_id,
                                Order.idempotency_key == clean_idem_key,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return OrderService._format_idempotent_checkout_response(
                            existing
                        )
                raise
            except FulfillmentFailedError as exc:
                # Savepoint rolled back cleanly: balance untouched, zero dangling orders
                raise ValueError(str(exc)) from exc

            return {
                "order_id": str(order.id),
                "service_type": service_type,
                "status": order.status,
                "confirmation_url": None,
                "charged_balance": int(total_cost),
                "charged_bonus": int(charged_bonus),
                "to_pay_rub": 0,
                "total_cost_rub": int(total_cost),
                "change_left_rub": 0,
                "auto_purchase_status": "completed",
            }

        # Branch B: External YooKassa topup (>= MIN_TOPUP_RUB) + auto_purchase metadata, ZERO reserves
        if getattr(user, "topup_blocked", False):
            raise ValueError(texts.TOPUP_ERROR_BLOCKED)

        wallet_avail = bal.available if use_balance else Decimal(0)
        missing = max(Decimal(0), total_cost - wallet_avail)
        to_pay = max(MIN_TOPUP_RUB, missing)
        change_left = max(Decimal(0), to_pay - missing)

        auto_purchase_payload = {
            "service_type": service_type,
            "operation": order_meta.get("operation"),
            "device_limit": final_devices,
            "duration_days": final_duration,
            "gb": int(gb) if gb is not None else None,
            "expected_price_rub": int(total_cost),
            "use_balance": bool(use_balance),
            "promo_snapshot": prepared["promo_snapshot"],
        }
        topup_meta = {
            "operation": "topup",
            "auto_purchase": auto_purchase_payload,
            "change_left_rub": int(change_left),
        }
        order, _is_new_order = await OrderService._create_yookassa_topup_order(
            session,
            user_id=user_id,
            amount_rub=to_pay,
            description=texts.CHECKOUT_DESCRIPTION_DEFAULT,
            return_url=return_url,
            metadata=topup_meta,
            bot_username=bot_username,
            idempotency_key=clean_idem_key,
        )
        return {
            "order_id": str(order.id),
            "service_type": "topup",
            "target_service_type": service_type,
            "status": order.status,
            "confirmation_url": order.payment_url,
            "charged_balance": 0,
            "charged_bonus": 0,
            "to_pay_rub": int(to_pay),
            "total_cost_rub": int(total_cost),
            "change_left_rub": int(change_left),
        }

    @staticmethod
    async def set_auto_renew(
        session: AsyncSession,
        user_id: int,
        *,
        standard: bool | None = None,
        white_internet: bool | None = None,
    ) -> dict:
        """Persist auto-renew preferences for wallet-balance renewal worker."""
        from database.repositories import vless_subscription_repo

        user = await OrderService._load_settlement_user(session, user_id)
        if user is None:
            raise ValueError("User not found")
        vless_sub = await vless_subscription_repo.get_subscription_by_user_id(
            session, user_id
        )
        if standard is not None:
            if vless_sub is None:
                vless_sub = await vless_subscription_repo.get_or_create_subscription(
                    session, user_id
                )
            vless_sub.auto_renew_enabled = bool(standard)
            from services.subscription import SubscriptionService

            await SubscriptionService._sync_access_state(
                session, user, vless_sub=vless_sub
            )
        wi_sub = await get_wi_sub_by_user_id(session, user_id)
        if white_internet is not None and wi_sub is not None:
            wi_sub.auto_renew_enabled = bool(white_internet)
        await session.flush()
        return {
            "standard": bool(vless_sub.auto_renew_enabled) if vless_sub else False,
            "white_internet": bool(wi_sub.auto_renew_enabled) if wi_sub else False,
        }

    @staticmethod
    async def record_gateway_refund(
        session: AsyncSession,
        order: Order,
        *,
        refunded_amount_rub: Decimal | None,
        is_partial: bool | None = None,
        refund_external_id: str | None = None,
        cumulative_absolute: bool = False,
        source: str = "gateway_refund",
    ) -> tuple[Order, bool]:
        """Owner-first refund recorder: ONLY updates order status/metadata and flags manual review.

        NEVER auto-revokes subscriptions, NEVER auto-creates refund_debit or financial_hold,
        and NEVER auto-reverses referral bonuses.

        Returns (order, should_alert_admin).
        """
        order_meta = dict(order.metadata_ or {})
        processed_refund_ids = list(order_meta.get("refund_external_ids") or [])
        prev_ext_id = order_meta.get("refund_external_id")
        if prev_ext_id and prev_ext_id not in processed_refund_ids:
            processed_refund_ids.append(prev_ext_id)

        if refund_external_id and refund_external_id in processed_refund_ids:
            logger.info(
                "Refund %s for order %s already recorded, ignoring duplicate",
                refund_external_id,
                order.id,
            )
            return order, False

        def _parse_nonneg_decimal(raw: object) -> Decimal | None:
            if raw is None:
                return None
            try:
                val = Decimal(str(raw))
            except (InvalidOperation, ValueError, TypeError):
                return None
            return val if val >= 0 else Decimal(0)

        prev_refunded = _parse_nonneg_decimal(
            order_meta.get("refunded_amount_rub")
        )
        if prev_refunded is None:
            prev_refunded = _parse_nonneg_decimal(
                order_meta.get("partial_refund_amount_rub")
            )
        if prev_refunded is None:
            prev_refunded = Decimal(0)

        prev_webhook_refunded = _parse_nonneg_decimal(
            order_meta.get("webhook_refunded_amount_rub")
        )
        prev_api_refunded = _parse_nonneg_decimal(
            order_meta.get("api_refunded_amount_rub")
        )
        if prev_webhook_refunded is None:
            if (
                prev_refunded > 0
                and prev_api_refunded is None
                and processed_refund_ids
            ):
                prev_webhook_refunded = prev_refunded
            else:
                prev_webhook_refunded = Decimal(0)
        if prev_api_refunded is None:
            if prev_refunded > 0 and not processed_refund_ids:
                prev_api_refunded = prev_refunded
            else:
                prev_api_refunded = Decimal(0)

        was_pending = order.status == OrderStatus.PENDING
        was_canceled = order.status == OrderStatus.CANCELED
        ext_id_added = False

        if refund_external_id:
            order_meta["refund_external_id"] = refund_external_id
            processed_refund_ids.append(refund_external_id)
            order_meta["refund_external_ids"] = processed_refund_ids
            ext_id_added = True

        if was_pending:
            order_meta["refunded_during_pending"] = True
        if was_canceled:
            order_meta["refund_received_on_canceled"] = True

        new_webhook_refunded = prev_webhook_refunded
        new_api_refunded = prev_api_refunded
        if refunded_amount_rub is None or refunded_amount_rub <= 0:
            effective_cumulative = (
                prev_refunded
                if prev_refunded > 0
                else (Decimal(0) if is_partial else order.amount_rub)
            )
            if not cumulative_absolute:
                order_meta["refund_amount_mismatch"] = (
                    f"Missing or invalid refund amount: {refunded_amount_rub}"
                )
        elif cumulative_absolute:
            new_api_refunded = max(prev_api_refunded, refunded_amount_rub)
            effective_cumulative = max(
                prev_refunded, new_api_refunded, new_webhook_refunded
            )
        else:
            new_webhook_refunded = prev_webhook_refunded + refunded_amount_rub
            effective_cumulative = max(
                prev_refunded, new_api_refunded, new_webhook_refunded
            )

        order_meta["webhook_refunded_amount_rub"] = str(new_webhook_refunded)
        order_meta["api_refunded_amount_rub"] = str(new_api_refunded)

        if effective_cumulative > order.amount_rub:
            order_meta["refund_amount_mismatch"] = (
                f"Refund cumulative {effective_cumulative} exceeds order {order.amount_rub}"
            )

        if is_partial is None:
            resolved_partial = (
                effective_cumulative > 0 and effective_cumulative < order.amount_rub
            )
        else:
            resolved_partial = bool(is_partial) and (
                effective_cumulative < order.amount_rub
            )

        already_same_final = (
            order.status == OrderStatus.REFUNDED
            and effective_cumulative <= prev_refunded
            and bool(order_meta.get("refund_alert_sent"))
        )
        if already_same_final:
            if (
                ext_id_added
                or new_webhook_refunded != prev_webhook_refunded
                or new_api_refunded != prev_api_refunded
            ):
                order_meta.pop("partial_refund_amount_rub", None)
                order.metadata_ = order_meta
                if hasattr(order, "_sa_instance_state"):
                    flag_modified(order, "metadata_")
                await session.flush()
            return order, False

        order.status = (
            OrderStatus.PARTIALLY_REFUNDED
            if resolved_partial
            else OrderStatus.REFUNDED
        )
        order.refunded_at = now_utc()
        order_meta["refunded_amount_rub"] = str(effective_cumulative)
        if resolved_partial:
            order_meta["partial_refund_amount_rub"] = str(effective_cumulative)
        else:
            order_meta.pop("partial_refund_amount_rub", None)
        order_meta["requires_manual_review"] = True
        order_meta["refund_source"] = source
        order_meta["refund_alert_sent"] = True
        order.metadata_ = order_meta
        if hasattr(order, "_sa_instance_state"):
            flag_modified(order, "metadata_")
        await session.flush()

        logger.warning(
            "Recorded %s refund for order %s (user %s, refunded=%s/%s RUB, ext=%s, source=%s) — flagged for manual review",
            "partial" if resolved_partial else "full",
            order.id,
            order.user_id,
            effective_cumulative,
            order.amount_rub,
            refund_external_id,
            source,
        )
        return order, True

    @staticmethod
    def flag_order_manual_review(
        order: Order,
        *,
        reason: str,
        is_partial_refund: bool = False,
        extra_meta: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        """Mark pending/quarantined order for manual review and return one-time alert dict."""
        order_meta = dict(order.metadata_ or {})
        order_meta["requires_manual_review"] = True
        order_meta["payment_mismatch_reason"] = reason
        if is_partial_refund:
            order_meta["is_partial_refund"] = True
        if extra_meta:
            order_meta.update(extra_meta)
        order.metadata_ = order_meta
        if hasattr(order, "_sa_instance_state"):
            flag_modified(order, "metadata_")
        return extract_manual_review_alert(order)

    @staticmethod
    async def apply_gateway_status(
        session: AsyncSession,
        order: Order,
        status_res: PaymentStatusResult | None,
        *,
        external_id: str | None,
        source: str,
        fallback_cancel_reason: str | None = None,
    ) -> GatewayStatusApplyResult:
        """Apply direct YooKassa status result (check_payment_status) onto a locked pending Order."""
        is_refunded = bool(getattr(status_res, "is_refunded", False)) if status_res else False
        is_partial = bool(getattr(status_res, "is_partial_refund", False)) if status_res else False
        refunded_amt = getattr(status_res, "refunded_amount_rub", None) if status_res else None
        mismatch_reason = getattr(status_res, "mismatch_reason", None) if status_res else None

        if status_res is not None and (is_refunded or is_partial):
            updated_ord, should_alert = await OrderService.record_gateway_refund(
                session,
                order,
                refunded_amount_rub=refunded_amt or order.amount_rub,
                is_partial=is_partial,
                cumulative_absolute=True,
                source=source,
            )
            return GatewayStatusApplyResult(
                order=updated_ord,
                refund_alert_needed=should_alert,
            )

        if status_res is not None and mismatch_reason:
            alert_info = OrderService.flag_order_manual_review(
                order, reason=str(mismatch_reason)
            )
            await session.flush()
            return GatewayStatusApplyResult(
                order=order,
                manual_review_alert=alert_info,
            )

        if status_res is not None and status_res.is_paid:
            paid_order, newly_paid = await OrderService._mark_order_paid_with_flag(
                session,
                order.id,
                external_id=external_id,
                paid_amount_rub=status_res.amount_rub,
            )
            target_order = paid_order or order
            if newly_paid and target_order.status == "paid":
                mark_notify_pending(target_order)
            alert_info = extract_manual_review_alert(target_order)
            await session.flush()
            return GatewayStatusApplyResult(
                order=target_order,
                newly_paid=newly_paid and target_order.status == "paid",
                manual_review_alert=alert_info,
            )

        if status_res is not None and status_res.is_canceled:
            OrderService.mark_order_canceled(
                order,
                reason="gateway_canceled",
                gateway_reason=status_res.cancellation_reason,
            )
            await session.flush()
        elif fallback_cancel_reason:
            OrderService.mark_order_canceled(order, reason=fallback_cancel_reason)
            await session.flush()
        return GatewayStatusApplyResult(order=order)

    @staticmethod
    async def process_webhook_event(
        session: AsyncSession,
        payload: dict,
        *,
        verified_refunded: bool = False,
        verified_partial_refund: bool = False,
        verified_refunded_amount_rub: Decimal | None = None,
    ) -> WebhookProcessResult:
        """Handle incoming webhook event (payment succeeded, canceled, or refund succeeded)."""
        gateway = get_payment_gateway("yookassa")
        result = await gateway.parse_webhook(payload)
        if not result.order_id and not result.external_id:
            logger.warning(
                "Received webhook without order_id or external_id: %s", payload
            )
            return WebhookProcessResult(order=None)

        order_row = None
        if result.order_id:
            try:
                order_uuid = uuid.UUID(result.order_id)
                order_row = (
                    await session.execute(
                        select(Order.id, Order.user_id).where(Order.id == order_uuid)
                    )
                ).one_or_none()
            except (ValueError, TypeError):
                pass

        related_id = result.related_external_id
        if not order_row and related_id:
            order_row = (
                await session.execute(
                    select(Order.id, Order.user_id).where(
                        Order.external_id == related_id
                    )
                )
            ).one_or_none()

        if not order_row and result.external_id:
            order_row = (
                await session.execute(
                    select(Order.id, Order.user_id).where(
                        Order.external_id == result.external_id
                    )
                )
            ).one_or_none()

        if not order_row:
            logger.warning(
                "Order not found for webhook: order_id=%s, ext_id=%s",
                result.order_id,
                result.external_id,
            )
            return WebhookProcessResult(order=None)

        target_order_id, target_user_id = order_row
        if target_user_id is not None:
            await acquire_user_account_lock(session, target_user_id)
            await session.scalar(
                select(User.id).where(User.id == target_user_id).with_for_update()
            )

        order = await session.scalar(
            select(Order).where(Order.id == target_order_id).with_for_update()
        )
        if not order:
            return WebhookProcessResult(order=None)

        # Verify gateway payment identity matches order.external_id
        if order.external_id:
            if (
                result.is_paid
                and result.external_id
                and order.external_id != result.external_id
            ):
                logger.warning(
                    "Order %s payment ID mismatch: order.external_id=%s, webhook.external_id=%s",
                    order.id,
                    order.external_id,
                    result.external_id,
                )
                order_meta = dict(order.metadata_ or {})
                order_meta["requires_manual_review"] = True
                order_meta["payment_id_mismatch"] = str(result.external_id)
                order.metadata_ = order_meta
                await session.flush()
                return WebhookProcessResult(order=order)
            if result.is_refunded and related_id and order.external_id != related_id:
                logger.warning(
                    "Order %s refund payment_id mismatch: order.external_id=%s, webhook.payment_id=%s",
                    order.id,
                    order.external_id,
                    related_id,
                )
                order_meta = dict(order.metadata_ or {})
                order_meta["requires_manual_review"] = True
                order_meta["refund_payment_id_mismatch"] = str(related_id)
                order.metadata_ = order_meta
                await session.flush()
                return WebhookProcessResult(order=order, refund_alert_needed=True)
            if (
                result.is_canceled
                and result.external_id
                and order.external_id != result.external_id
            ):
                logger.warning(
                    "Order %s cancel payment ID mismatch: order.external_id=%s, webhook.external_id=%s",
                    order.id,
                    order.external_id,
                    result.external_id,
                )
                order_meta = dict(order.metadata_ or {})
                order_meta["requires_manual_review"] = True
                order_meta["cancel_payment_id_mismatch"] = str(result.external_id)
                order.metadata_ = order_meta
                await session.flush()
                return WebhookProcessResult(order=order)

        if result.is_paid:
            if (verified_refunded or verified_partial_refund) and order.status in (
                "pending",
                "canceled",
            ):
                ext_marker = str(result.external_id) if result.external_id else True
                order_meta = dict(order.metadata_ or {})
                order_meta["late_payment_after_api_refund"] = ext_marker
                order.metadata_ = order_meta
                updated, should_alert = await OrderService.record_gateway_refund(
                    session,
                    order,
                    refunded_amount_rub=verified_refunded_amount_rub or order.amount_rub,
                    is_partial=verified_partial_refund,
                    cumulative_absolute=True,
                    source="late_payment_after_api_refund",
                )
                return WebhookProcessResult(order=updated, refund_alert_needed=should_alert)

            paid_order, newly_paid = await OrderService._mark_order_paid_with_flag(
                session,
                order.id,
                external_id=result.external_id,
                paid_amount_rub=result.amount_rub,
            )
            if paid_order is None:
                if OrderService.is_gateway_canceled(order.metadata_):
                    logger.warning(
                        "Ignoring payment.succeeded webhook for gateway_canceled order %s (ext_id=%s)",
                        order.id,
                        result.external_id,
                    )
                    return WebhookProcessResult(order=order)
                if (order.metadata_ or {}).get("underpaid"):
                    return WebhookProcessResult(order=order)
                return WebhookProcessResult(order=None)
            return WebhookProcessResult(order=paid_order, newly_paid=newly_paid)

        if result.is_canceled:
            if order.status == "pending":
                OrderService.mark_order_canceled(order, reason="gateway_canceled")
                await session.flush()
                logger.info(
                    "Order %s marked canceled via gateway webhook (external_id=%s)",
                    order.id,
                    result.external_id,
                )
            return WebhookProcessResult(order=order)

        if result.is_refunded:
            updated_ord, should_alert = await OrderService.process_refund_webhook(
                session,
                order,
                refund_amount=result.amount_rub,
                refund_external_id=result.external_id,
                already_locked=True,
            )
            return WebhookProcessResult(order=updated_ord, refund_alert_needed=should_alert)

        mismatch_reason = result.mismatch_reason
        if mismatch_reason or (result.event_type == "payment.succeeded" and not result.is_paid):
            logger.critical(
                "Webhook currency/amount/status mismatch for order %s (ext_id=%s, event=%s, amount=%s, reason=%s)",
                order.id,
                result.external_id,
                result.event_type,
                result.amount_rub,
                mismatch_reason,
            )
            order_meta = dict(order.metadata_ or {})
            order_meta["requires_manual_review"] = True
            order_meta["payment_amount_mismatch"] = str(
                mismatch_reason
                or f"event={result.event_type}, amount={result.amount_rub}"
            )
            order.metadata_ = order_meta
            await session.flush()
            return WebhookProcessResult(order=order, amount_mismatch=True)

        logger.info(
            "Webhook event %s for order %s has no actionable transition, acknowledging",
            result.event_type,
            order.id,
        )
        return WebhookProcessResult(order=order)

    @staticmethod
    async def process_refund_webhook(
        session: AsyncSession,
        order: Order,
        *,
        refund_amount: Decimal | None,
        refund_external_id: str | None = None,
        already_locked: bool = False,
    ) -> tuple[Order | None, bool]:
        """Owner-first refund webhook handler: records refund & flags manual review for ANY order status."""
        if not already_locked:
            if order.user_id is not None:
                await acquire_user_account_lock(session, order.user_id)
                await session.scalar(
                    select(User.id).where(User.id == order.user_id).with_for_update()
                )
            locked_order = await session.scalar(
                select(Order).where(Order.id == order.id).with_for_update()
            )
            if not locked_order:
                return None, False
            order = locked_order

        updated, should_alert = await OrderService.record_gateway_refund(
            session,
            order,
            refunded_amount_rub=refund_amount,
            refund_external_id=refund_external_id,
            cumulative_absolute=False,
            source="yookassa_refund_webhook",
        )
        return updated, should_alert


async def process_yookassa_payload_in_session(
    session: AsyncSession,
    payload: dict,
    *,
    event: str,
    request_id: str,
    is_existing_event: bool,
    verified_refunded: bool = False,
    verified_partial_refund: bool = False,
    verified_refunded_amount_rub: Decimal | None = None,
):
    """Apply a validated YooKassa webhook payload in a DB session and prepare alert/notify payloads."""
    from config.enums import WebhookInboxStatus
    from services.order_notifications import build_refund_alert_info_from_order

    obj = payload.get("object") or {}
    outcome = await OrderService.process_webhook_event(
        session,
        payload,
        verified_refunded=verified_refunded,
        verified_partial_refund=verified_partial_refund,
        verified_refunded_amount_rub=verified_refunded_amount_rub,
    )
    order = outcome.order
    order_meta = (order.metadata_ or {}) if order else {}
    refund_alert_info = None

    if not order:
        if event == "refund.succeeded":
            amount_obj = obj.get("amount") or {}
            metadata = obj.get("metadata") or {}
            refund_alert_info = {
                "order_id": metadata.get("order_id"),
                "user_id": None,
                "service_type": "unknown",
                "status": "not_found",
                "order_amount_rub": None,
                "refunded_amount_rub": amount_obj.get("value") if isinstance(amount_obj, dict) else None,
                "payment_id": obj.get("payment_id") or "",
                "refund_id": obj.get("id") or "",
                "order_not_found": True,
                "note": "Заказ не найден в БД при получении refund.succeeded",
            }
            inbox_status = WebhookInboxStatus.DEAD.value
        elif event in ("payment.succeeded", "payment.canceled", "payment.waiting_for_capture"):
            inbox_status = WebhookInboxStatus.PENDING.value
        elif is_existing_event:
            inbox_status = WebhookInboxStatus.DEAD.value
        else:
            inbox_status = WebhookInboxStatus.PENDING.value
    elif outcome.amount_mismatch:
        logger.critical(
            "[%s] YooKassa webhook %s for order %s flagged payment_amount_mismatch (%s); marking inbox dead",
            request_id,
            event,
            order.id,
            order_meta.get("payment_amount_mismatch"),
        )
        inbox_status = WebhookInboxStatus.DEAD.value
    else:
        inbox_status = WebhookInboxStatus.SUCCEEDED.value

    notify_order_info = None
    if order and order.status == "paid" and outcome.newly_paid:
        mark_notify_pending(order)
        notify_order_info = (order.id, order.user_id)
        await session.flush()

    if order is not None and (
        outcome.refund_alert_needed
        or (event == "refund.succeeded" and order_meta.get("refund_payment_id_mismatch"))
    ):
        refund_alert_info = build_refund_alert_info_from_order(
            order,
            fallback_refund_id=str(obj.get("id") or "") if event == "refund.succeeded" else None,
            fallback_payment_id=str(obj.get("payment_id") or obj.get("id") or ""),
        )

    admin_alert_info = (
        None
        if refund_alert_info is not None
        else extract_manual_review_alert(order, require_mismatch_key=True)
    )
    return order, inbox_status, notify_order_info, admin_alert_info, refund_alert_info
