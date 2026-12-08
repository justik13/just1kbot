"""Backstop for order-credited push notifications (late top-up delivery).

Scenario: the user paid, the money was held (or the Telegram send failed),
the user left the payment screen — and the credit lands later. The webhook
and the ``order_check`` button deliver the push when the user is present;
this worker scans orders with an outstanding notification debt
(``Order.metadata_['late_notify_pending']``) and delivers the push
proactively, wherever the user is in the bot.

Safety properties (money is never touched here, only notification metadata):

* An order is notified only if a ``payment_credit`` ledger row exists for it
  — uncredited (still held) orders are skipped without consuming attempts.
* Attempts are bounded (``MAX_NOTIFY_ATTEMPTS``); afterwards the debt is
  dropped with a log instead of retrying forever (e.g. bot blocked).
* Each order is processed in its own session so one failure cannot poison
  the batch.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import html
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from cachetools import TTLCache
from sqlalchemy import func, or_, select

from bot import texts
from bot.keyboards.notifications import (
    get_referral_bonus_keyboard,
)
from config.constants import WORKER_ERROR_SLEEP_INTERVAL
from database.connection import session_scope
from database.models import AccountLedgerEntry, Order, User
from database.repositories.account_ledger_repo import get_account_balance
from services.order_notifications import (
    LATE_NOTIFY_ATTEMPTS_KEY,
    LATE_NOTIFY_PENDING_KEY,
    REFERRER_ATTEMPTS_KEY,
    REFERRER_PENDING_KEY,
    mark_notified,
    mark_referrer_notified,
)
from utils.datetime_helpers import now_utc
from utils.telegram import EFFECT_CONFETTI, EFFECT_FIRE, is_terminal_telegram_error, safe_send_message

logger = logging.getLogger(__name__)

NotifyResult = bool | Literal["forbidden", "network"]

_TRANSIENT_NETWORK_ERRORS = (
    TelegramNetworkError,
    TelegramServerError,
    aiohttp.ClientError,
    asyncio.TimeoutError,
    OSError,
)

CREDIT_NOTIFY_INTERVAL = 300.0
CREDIT_NOTIFY_START_DELAY = 60.0
CREDIT_NOTIFY_BATCH_SIZE = 20
MAX_NOTIFY_ATTEMPTS = 10
CREDIT_NOTIFY_RETENTION_DAYS = 30
CREDIT_NOTIFY_CACHE_TTL = 900.0
_blocked_orders_cache: TTLCache[Any, float] = TTLCache(maxsize=2000, ttl=CREDIT_NOTIFY_CACHE_TTL)


async def credit_notifications_loop(
    bot: Bot,
    shutdown_event: asyncio.Event,
):
    try:
        await asyncio.wait_for(
            shutdown_event.wait(),
            timeout=CREDIT_NOTIFY_START_DELAY,
        )
        logger.info("Credit-notify worker stopped during start delay (shutdown)")
        return
    except asyncio.TimeoutError:
        pass

    while not shutdown_event.is_set():
        try:
            delivered = await deliver_pending_credit_notifications(bot)
            if delivered:
                logger.info(
                    "Credit-notify worker delivered %s late push(es)", delivered
                )
        except asyncio.CancelledError:
            logger.info("Credit-notify worker cancelled")
            break
        except Exception as e:
            logger.error(
                "Credit-notify worker cycle failed: %s", e, exc_info=True
            )
            if shutdown_event.is_set():
                break
            try:
                await asyncio.wait_for(
                    shutdown_event.wait(),
                    timeout=WORKER_ERROR_SLEEP_INTERVAL,
                )
                break
            except asyncio.TimeoutError:
                continue

        try:
            await asyncio.wait_for(
                shutdown_event.wait(),
                timeout=CREDIT_NOTIFY_INTERVAL,
            )
            break
        except asyncio.TimeoutError:
            continue

    logger.info("Credit-notify worker stopped gracefully")


async def deliver_pending_credit_notifications(bot: Bot) -> int:
    """One pass over orders with notification debt. Returns delivered count."""
    cached_blocked = list(_blocked_orders_cache.keys())
    async with session_scope() as session:
        stmt = (
            select(Order.id)
            .where(
                Order.status == "paid",
                or_(
                    Order.metadata_[LATE_NOTIFY_PENDING_KEY].astext
                    == "true",
                    Order.metadata_.has_key(REFERRER_PENDING_KEY),
                ),
            )
        )
        if cached_blocked:
            stmt = stmt.where(Order.id.notin_(cached_blocked))
        stmt = stmt.order_by(Order.created_at.asc()).limit(CREDIT_NOTIFY_BATCH_SIZE)
        rows = (await session.execute(stmt)).scalars().all()
        order_ids = list(rows)

    delivered = 0
    for order_id in order_ids:
        try:
            if await _deliver_one(bot, order_id):
                delivered += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(
                "Credit-notify delivery failed for order %s: %s",
                order_id,
                e,
                exc_info=True,
            )
    return delivered


def _format_credit_push_text(
    service_type: str,
    *,
    device_limit: int | None,
    is_tariff_change: bool,
    operation_kind: str | None = None,
    traffic_bytes: int = 0,
    duration_days: int,
    amount_rub: int | Decimal,
    real_available: int,
    bonus_available: int,
    auto_purchase_status: str | None = None,
    auto_purchase_error: str | None = None,
) -> str:
    """Build push notification text for a credited topup or tariff order."""
    if service_type == "topup":
        if auto_purchase_status in ("insufficient_balance", "failed"):
            err_line = (
                f"\nПричина: {html.escape(str(auto_purchase_error))}"
                if auto_purchase_error
                else ""
            )
            bonus_line = (
                f"\nБонусы: <b>{bonus_available} ₽</b>"
                if bonus_available > 0
                else ""
            )
            return (
                f"✅ Баланс пополнен на <b>{int(amount_rub)} ₽</b>.\n\n"
                f"Деньги на счёте, но тариф не активировался автоматически.{err_line}\n\n"
                + texts.BALANCE_BALANCE.format(
                    int_snapshot_real_available=real_available
                )
                + bonus_line
            )
        return (
            f"{texts.TOPUP_CREDITED_NOTICE}\n\n"
            + texts.BALANCE_BALANCE.format(
                int_snapshot_real_available=real_available
            )
        )
    op_lower = str(operation_kind or "").lower()
    is_renewal = op_lower in {"renew", "renewal"}
    if service_type == "white_internet":
        if op_lower == "topup":
            pack_gb = max(1, round((traffic_bytes or 0) / (1024**3)))
            tariff_name = f"Белый интернет (+{pack_gb} ГБ)"
            operation = texts.PAYMENT_OP_TITLE_WI_TRAFFIC_TOPUP
        else:
            tariff_name = f"Белый интернет ({device_limit or 1} устр.)"
            if op_lower == "add_device_slot" or duration_days <= 0:
                operation = texts.PAYMENT_OP_TITLE_WI_ADD_SLOTS
            elif is_renewal:
                operation = texts.PAYMENT_OP_TITLE_WI_RENEWED
            else:
                operation = texts.PAYMENT_OP_TITLE_WI_BOUGHT
    else:
        limit_val = device_limit or 2
        tariff_name = f"Стандарт ({limit_val} устр.)"
        if op_lower == "upgrade":
            operation = texts.PAYMENT_OP_TITLE_WI_ADD_SLOTS
        elif is_tariff_change:
            operation = texts.PAYMENT_OP_TITLE_CHANGE
        elif is_renewal:
            operation = texts.PAYMENT_OP_TITLE_RENEWAL
        else:
            operation = texts.PURCHASE_COMPLETED
    duration_text = f"{duration_days} дн." if duration_days > 0 else "до конца текущего срока"
    return texts.PAYMENT_PURCHASE_SUCCESS_CARD.format(
        operation_title=operation,
        tariff_name=tariff_name,
        duration_text=duration_text,
        charged=int(amount_rub),
        real_balance=real_available,
        bonus_balance=bonus_available,
    )


async def notify_order_credited(
    bot,
    session,
    order: Order,
    user: User | None,
) -> bool:
    """Send immediate credit push notification from payment webhook."""
    try:
        if not user or not user.telegram_id:
            return False
        balance = await get_account_balance(session, user_id=user.id)
        meta = order.metadata_ or {}
        ap_status = meta.get("auto_purchase_status")
        ap_summary = meta.get("auto_purchase_summary") if isinstance(meta.get("auto_purchase_summary"), dict) else None
        if order.service_type == "topup" and ap_status == "completed" and ap_summary:
            raw_charged = ap_summary.get("charged_rub")
            text = _format_credit_push_text(
                str(ap_summary.get("service_type") or "standard"),
                device_limit=ap_summary.get("device_limit"),
                is_tariff_change=False,
                operation_kind=ap_summary.get("operation"),
                traffic_bytes=int(ap_summary.get("traffic_bytes") or 0),
                duration_days=int(ap_summary.get("duration_days") or 0),
                amount_rub=raw_charged if raw_charged is not None else (order.amount_rub or 0),
                real_available=int(balance.real_available),
                bonus_available=int(balance.bonus_available),
            )
        else:
            text = _format_credit_push_text(
                order.service_type,
                device_limit=order.device_limit,
                is_tariff_change=bool(meta.get("is_tariff_change")),
                operation_kind=meta.get("operation"),
                traffic_bytes=order.traffic_bytes or 0,
                duration_days=order.duration_days or 0,
                amount_rub=order.amount_rub or 0,
                real_available=int(balance.real_available),
                bonus_available=int(balance.bonus_available),
                auto_purchase_status=str(ap_status) if ap_status else None,
                auto_purchase_error=(
                    str(meta.get("auto_purchase_error"))
                    if meta.get("auto_purchase_error")
                    else None
                ),
            )
        is_ap_error = order.service_type == "topup" and ap_status in ("insufficient_balance", "failed")
        sent_id = await safe_send_message(
            bot,
            user.telegram_id,
            text,
            message_effect_id=None if is_ap_error else EFFECT_CONFETTI,
        )
        return sent_id is not None
    except Exception as exc:
        logger.warning(
            "Could not notify user %s of credited order %s: %s",
            getattr(user, "id", "?"),
            getattr(order, "id", "?"),
            exc,
            exc_info=True,
        )
        return False


async def _send_late_push(
    bot: Bot,
    service_type: str,
    fields: dict,
    telegram_id: int,
    real_available: int,
    bonus_available: int,
) -> NotifyResult:
    """Compact proactive push for a credited order (no DB access).

    Uses only the worker-allowed presentation adapters (``bot.texts``,
    ``bot.keyboards``) plus ``utils.telegram`` delivery.
    Returns True only when Telegram accepted the message.
    """
    try:
        text = _format_credit_push_text(
            service_type,
            device_limit=fields["device_limit"],
            is_tariff_change=bool(fields["is_tariff_change"]),
            operation_kind=fields.get("operation"),
            traffic_bytes=int(fields.get("traffic_bytes") or 0),
            duration_days=fields["duration_days"],
            amount_rub=fields["amount_rub"],
            real_available=real_available,
            bonus_available=bonus_available,
            auto_purchase_status=fields.get("auto_purchase_status"),
            auto_purchase_error=fields.get("auto_purchase_error"),
        )
        is_ap_error = service_type == "topup" and fields.get("auto_purchase_status") in (
            "insufficient_balance",
            "failed",
        )
        sent_id = await safe_send_message(
            bot,
            telegram_id,
            text,
            message_effect_id=None if is_ap_error else EFFECT_CONFETTI,
            raise_forbidden=True,
        )
        return True if sent_id is not None else "network"
    except Exception as exc:
        if is_terminal_telegram_error(exc):
            return "forbidden"
        if isinstance(exc, _TRANSIENT_NETWORK_ERRORS):
            logger.warning("Credit-notify transient network error: %s", exc)
            return "network"
        logger.warning("Credit-notify send failed: %s", exc)
        return False


async def _send_referrer_push(bot: Bot, referrer: dict) -> NotifyResult:
    """Proactive push for a referral bonus (no DB access)."""
    try:
        bonus = int(referrer["bonus"])
        rate_pct = referrer.get("bonus_rate_pct")
        bonus_balance = referrer.get("bonus_balance")
        tier_upgraded = bool(referrer.get("tier_upgraded"))
        new_tier_name = referrer.get("new_tier_name")
        new_rate_pct = referrer.get("new_rate_pct")

        if (
            tier_upgraded
            and new_tier_name
            and new_rate_pct is not None
            and rate_pct is not None
            and bonus_balance is not None
        ):
            text = texts.REFERRAL_BONUS_WITH_UPGRADE_NOTIFICATION.format(
                bonus=bonus,
                rate_pct=rate_pct,
                bonus_balance=bonus_balance,
                tier_name=new_tier_name,
                new_rate_pct=new_rate_pct,
            )
        elif rate_pct is not None and bonus_balance is not None:
            text = texts.REFERRAL_BONUS_ACCREDITED_DETAILED.format(
                bonus=bonus,
                rate_pct=rate_pct,
                bonus_balance=bonus_balance,
            )
        else:
            text = texts.REFERRAL_BONUS_ACCREDITED.format(
                bonus=bonus
            )

        sent_id = await safe_send_message(
            bot,
            referrer["telegram_id"],
            text,
            reply_markup=get_referral_bonus_keyboard(),
            message_effect_id=EFFECT_FIRE,
            raise_forbidden=True,
        )

        return True if sent_id is not None else "network"
    except Exception as exc:
        if is_terminal_telegram_error(exc):
            return "forbidden"
        if isinstance(exc, _TRANSIENT_NETWORK_ERRORS):
            logger.warning("Credit-notify referrer transient network error: %s", exc)
            return "network"
        logger.warning("Credit-notify referrer send failed: %s", exc)
        return False


async def _deliver_one(bot: Bot, order_id) -> bool:
    """Deliver outstanding pushes for one order. True if anything delivered.

    Owner and referrer debts are fully independent: the webhook/button may
    clear the owner debt first without touching the referrer one.

    Three phases so the row lock is never held during Telegram I/O:

    1. Snapshot (short read-only session): eligibility + plain scalars.
    2. Send (no session at all): owner push and/or referrer push.
    3. Finalize (brief locked session): re-check each debt is still open
       (a concurrent webhook/button may have delivered first), then clear
       markers or record the failed attempt.
    """
    snap = await _snapshot(order_id)
    if snap is None:
        _blocked_orders_cache[order_id] = time.monotonic()
        return False
    owner, ref = snap["owner"], snap["referrer"]
    if owner is None and ref is None:
        _blocked_orders_cache[order_id] = time.monotonic()
        return False
    if owner is not None and owner["kind"] == "anomaly":
        await _finalize_attempt(order_id)
        return False
    if owner is not None and owner["kind"] == "drop":
        await _drop_debts(order_id, owner=True, referrer=False)
        owner = None
        if ref is None:
            _blocked_orders_cache[order_id] = time.monotonic()
            return False
    if ref is not None and ref["kind"] == "drop":
        await _drop_debts(order_id, owner=False, referrer=True)
        ref = None
        if owner is None:
            _blocked_orders_cache[order_id] = time.monotonic()
            return False

    owner_ok = (
        await _send_late_push(
            bot,
            owner["service_type"],
            owner["fields"],
            owner["telegram_id"],
            owner["real_available"],
            owner["bonus_available"],
        )
        if owner is not None
        else None
    )
    ref_ok = (
        await _send_referrer_push(bot, ref) if ref is not None else None
    )
    return await _finalize_delivery(order_id, owner_ok, ref_ok)


async def _snapshot(order_id) -> dict | None:
    """Read-only snapshot of both debts. None = nothing to do (no writes)."""
    async with session_scope() as session:
        order = await session.get(Order, order_id)
        if order is None:
            return None
        meta = dict(order.metadata_ or {})
        owner = None
        if meta.get(LATE_NOTIFY_PENDING_KEY):
            # Status is re-checked under lock at finalize time as well; an
            # early drop here avoids wasting a send on a refunded order.
            if order.status != "paid":
                owner = {"kind": "drop"}
            else:
                if order.service_type == "topup":
                    # Never notify topup without an actual credit in the ledger.
                    has_credit = await session.scalar(
                        select(func.count(AccountLedgerEntry.id)).where(
                            AccountLedgerEntry.order_id == order.id,
                            AccountLedgerEntry.entry_type == "payment_credit",
                        )
                    )
                    if not has_credit:
                        logger.warning(
                            "Credit-notify skips order %s: paid topup without payment_credit",
                            order.id,
                        )
                        owner = {"kind": "anomaly"}

                if owner is None:
                    user = await session.get(User, order.user_id)
                    # Already synced as blocked by another path (broadcast,
                    # WI traffic, expiry notifications): do not burn attempts
                    # on a walled user.
                    anchor_time = order.paid_at or order.created_at
                    expired_retention = bool(
                        anchor_time
                        and (now_utc() - anchor_time) > timedelta(days=CREDIT_NOTIFY_RETENTION_DAYS)
                    )
                    if (
                        user is None
                        or not user.telegram_id
                        or (user.is_bot_blocked and expired_retention)
                    ):
                        owner = {"kind": "drop"}
                    elif user.is_bot_blocked:
                        owner = None
                    else:
                        balance = await get_account_balance(
                            session, user_id=user.id
                        )
                        owner_meta = order.metadata_ or {}
                        ap_status = owner_meta.get("auto_purchase_status")
                        ap_summary = (
                            owner_meta.get("auto_purchase_summary")
                            if isinstance(owner_meta.get("auto_purchase_summary"), dict)
                            else None
                        )
                        if order.service_type == "topup" and ap_status == "completed" and ap_summary:
                            effective_service = str(ap_summary.get("service_type") or "standard")
                            raw_charged = ap_summary.get("charged_rub")
                            fields_dict = {
                                "id": order.id,
                                "amount_rub": raw_charged if raw_charged is not None else (order.amount_rub or 0),
                                "duration_days": int(ap_summary.get("duration_days") or 0),
                                "device_limit": ap_summary.get("device_limit"),
                                "traffic_bytes": int(ap_summary.get("traffic_bytes") or 0),
                                "context": owner_meta.get("context"),
                                "operation": ap_summary.get("operation"),
                                "is_tariff_change": False,
                                "auto_purchase_status": "completed",
                                "auto_purchase_error": None,
                            }
                        else:
                            effective_service = order.service_type
                            fields_dict = {
                                "id": order.id,
                                "amount_rub": order.amount_rub or 0,
                                "duration_days": int(order.duration_days or 0),
                                "device_limit": order.device_limit,
                                "traffic_bytes": order.traffic_bytes or 0,
                                "context": owner_meta.get("context"),
                                "operation": owner_meta.get("operation"),
                                "is_tariff_change": bool(owner_meta.get("is_tariff_change")),
                                "auto_purchase_status": str(ap_status) if ap_status else None,
                                "auto_purchase_error": (
                                    str(owner_meta.get("auto_purchase_error"))
                                    if owner_meta.get("auto_purchase_error")
                                    else None
                                ),
                            }
                        owner = {
                            "kind": "send",
                            "service_type": effective_service,
                            "fields": fields_dict,
                            "telegram_id": user.telegram_id,
                            "real_available": int(balance.real_available),
                            "bonus_available": int(balance.bonus_available),
                        }

        referrer = None
        debt = meta.get(REFERRER_PENDING_KEY)
        if isinstance(debt, dict) and debt.get("user_id") is not None:
            ref_user = await session.get(User, debt["user_id"])
            try:
                bonus = int(Decimal(str(debt.get("bonus", "0"))))
            except (InvalidOperation, TypeError, ValueError):
                bonus = 0
            anchor_time = order.paid_at or order.created_at
            expired_retention = bool(
                anchor_time
                and (now_utc() - anchor_time) > timedelta(days=CREDIT_NOTIFY_RETENTION_DAYS)
            )
            if (
                order.status != "paid"
                or ref_user is None
                or not ref_user.telegram_id
                or bonus <= 0
                or (ref_user.is_bot_blocked and expired_retention)
            ):
                referrer = {"kind": "drop"}
            elif ref_user.is_bot_blocked:
                referrer = None
            else:
                ref_balance = await get_account_balance(session, user_id=ref_user.id)
                referrer = {
                    "kind": "send",
                    "telegram_id": ref_user.telegram_id,
                    "bonus": bonus,
                    "bonus_balance": int(ref_balance.bonus_available),
                    "bonus_rate_pct": debt.get("bonus_rate_pct"),
                    "tier_upgraded": bool(debt.get("tier_upgraded")),
                    "new_tier_name": debt.get("new_tier_name"),
                    "new_rate_pct": debt.get("new_rate_pct"),
                }

        if owner is None and referrer is None:
            return None
        return {"owner": owner, "referrer": referrer}


async def _finalize_delivery(
    order_id, owner_ok: NotifyResult | None, ref_ok: NotifyResult | None
) -> bool:
    """Re-check each debt under a brief row lock, then clear or count."""
    delivered = False
    async with session_scope() as session:
        order = await session.get(Order, order_id, with_for_update=True)
        if order is None:
            return False

        if order.status != "paid":
            mark_notified(order)
            mark_referrer_notified(order)
            _blocked_orders_cache.pop(order_id, None)
            logger.info(
                "Credit-notify drops debts for order %s: status is %s, not paid",
                order.id,
                order.status,
            )
            return False

        if owner_ok is not None and (order.metadata_ or {}).get(LATE_NOTIFY_PENDING_KEY):
            if owner_ok is True:
                mark_notified(order)
                logger.info(
                    "Credit-notify delivered late push for order %s", order.id
                )
                delivered = True
            elif owner_ok == "forbidden":
                user = await session.get(User, order.user_id)
                if user:
                    user.is_bot_blocked = True
                    await session.flush()
                logger.info(
                    "Credit-notify owner %s blocked bot for order %s, debt preserved",
                    order.user_id,
                    order.id,
                )
            elif owner_ok == "network":
                logger.debug(
                    "Credit-notify deferred order %s due to transient network error (attempt budget preserved)",
                    order.id,
                )
            elif _note_failed_owner_attempt(order) is None:
                logger.warning(
                    "Credit-notify gives up on order %s", order.id
                )

        if ref_ok is not None and (order.metadata_ or {}).get(REFERRER_PENDING_KEY):
            if ref_ok is True:
                mark_referrer_notified(order)
                logger.info(
                    "Credit-notify delivered referrer push for order %s",
                    order.id,
                )
                delivered = True
            elif ref_ok == "forbidden":
                debt = (order.metadata_ or {}).get(REFERRER_PENDING_KEY) or {}
                ref_user_id = debt.get("user_id")
                if ref_user_id:
                    ref_user = await session.get(User, ref_user_id)
                    if ref_user:
                        ref_user.is_bot_blocked = True
                        await session.flush()
                logger.info(
                    "Credit-notify referrer %s blocked bot for order %s, debt preserved",
                    ref_user_id,
                    order.id,
                )
            elif ref_ok == "network":
                logger.debug(
                    "Credit-notify deferred referrer push for order %s due to transient network error (attempt budget preserved)",
                    order.id,
                )
            elif _note_failed_referrer_attempt(order) is None:
                logger.warning(
                    "Credit-notify gives up on referrer push for order %s",
                    order.id,
                )

        meta = order.metadata_ or {}
        has_remaining_debt = bool(
            meta.get(LATE_NOTIFY_PENDING_KEY) or meta.get(REFERRER_PENDING_KEY)
        )
        if has_remaining_debt and (
            owner_ok == "forbidden"
            or ref_ok == "forbidden"
            or (owner_ok is None and meta.get(LATE_NOTIFY_PENDING_KEY))
            or (ref_ok is None and meta.get(REFERRER_PENDING_KEY))
        ):
            _blocked_orders_cache[order_id] = time.monotonic()
        elif not has_remaining_debt:
            _blocked_orders_cache.pop(order_id, None)

    return delivered


async def _drop_debts(order_id, *, owner: bool, referrer: bool) -> None:
    """Clear dead debts under a brief row lock."""
    async with session_scope() as session:
        order = await session.get(Order, order_id, with_for_update=True)
        if order is None:
            return
        if owner:
            mark_notified(order)
        if referrer:
            mark_referrer_notified(order)
        meta = order.metadata_ or {}
        has_remaining_debt = bool(
            meta.get(LATE_NOTIFY_PENDING_KEY) or meta.get(REFERRER_PENDING_KEY)
        )
        if not has_remaining_debt:
            _blocked_orders_cache.pop(order_id, None)
        logger.info("Credit-notify drops dead debt for order %s", order.id)


async def _finalize_attempt(order_id) -> None:
    """Bounded attempt accounting for the anomaly path (no credit)."""
    async with session_scope() as session:
        order = await session.get(Order, order_id, with_for_update=True)
        if order is None:
            return
        if not (order.metadata_ or {}).get(LATE_NOTIFY_PENDING_KEY):
            return
        if _note_failed_owner_attempt(order) is None:
            logger.warning(
                "Credit-notify gives up on anomalous order %s", order.id
            )


def _note_failed_owner_attempt(order: Order) -> int | None:
    """Record one failed owner delivery attempt on fresh order metadata."""
    meta = dict(order.metadata_ or {})
    attempts = int(meta.get(LATE_NOTIFY_ATTEMPTS_KEY, 0) or 0) + 1
    if attempts >= MAX_NOTIFY_ATTEMPTS:
        mark_notified(order)
        return None
    meta[LATE_NOTIFY_ATTEMPTS_KEY] = attempts
    order.metadata_ = meta
    return attempts


def _note_failed_referrer_attempt(order: Order) -> int | None:
    """Record one failed referrer delivery attempt on fresh order metadata."""
    meta = dict(order.metadata_ or {})
    attempts = int(meta.get(REFERRER_ATTEMPTS_KEY, 0) or 0) + 1
    if attempts >= MAX_NOTIFY_ATTEMPTS:
        mark_referrer_notified(order)
        return None
    meta[REFERRER_ATTEMPTS_KEY] = attempts
    order.metadata_ = meta
    return attempts
