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
    get_action_notification_keyboard,
    get_admin_finances_keyboard,
    get_admin_refund_alert_keyboard,
    get_referral_bonus_keyboard,
)
from bot.keyboards.rich_notifications import (
    build_purchase_rich_blocks,
    build_referral_bonus_rich_blocks,
    build_topup_rich_blocks,
)
from bot.keyboards.rich_ui import format_balance_summary, send_rich_or_html
from config.constants import WORKER_ERROR_SLEEP_INTERVAL
from config.settings import get_settings
from database.connection import session_scope
from database.models import (
    AccountLedgerEntry,
    Order,
    User,
    VlessSubscription,
    WhiteInternetSubscription,
)
from database.repositories.account_ledger_repo import get_account_balance
from services.order_notifications import (
    LATE_NOTIFY_ATTEMPTS_KEY,
    LATE_NOTIFY_PENDING_KEY,
    REFERRER_ATTEMPTS_KEY,
    REFERRER_PENDING_KEY,
    is_notify_pending,
    mark_notified,
    mark_referrer_notified,
)
from utils.datetime_helpers import format_datetime_msk, is_permanent_subscription, now_utc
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


async def _load_sub_expires_at(session, user_id: int, service_type: str):
    """Fetch current expiration datetime for Standard or White Internet receipt."""
    if service_type == "standard":
        dt = await session.scalar(
            select(VlessSubscription.expires_at).where(VlessSubscription.user_id == user_id)
        )
    elif service_type == "white_internet":
        dt = await session.scalar(
            select(WhiteInternetSubscription.expires_at)
            .where(WhiteInternetSubscription.user_id == user_id)
            .order_by(WhiteInternetSubscription.id.desc())
            .limit(1)
        )
    else:
        return None
    if dt is not None and (is_permanent_subscription(dt) or dt <= now_utc()):
        return None
    return dt


def _build_credit_push_payload(
    service_type: str,
    *,
    device_limit: int | None,
    is_tariff_change: bool,
    operation_kind: str | None = None,
    traffic_bytes: int = 0,
    duration_days: int,
    expires_at=None,
    amount_rub: int | Decimal,
    real_available: int,
    bonus_available: int,
    debt_rub: int = 0,
    auto_purchase_status: str | None = None,
    auto_purchase_error: str | None = None,
) -> tuple[str, list[Any], bool]:
    """Build (fallback_html, rich_blocks, is_ap_error) for a credited order push."""
    bal_summary = format_balance_summary(real_available, bonus_available, debt_rub)
    if service_type == "topup":
        is_ap_error = auto_purchase_status in ("insufficient_balance", "failed")
        if is_ap_error:
            err_line = (
                f"\nПричина: {html.escape(str(auto_purchase_error))}"
                if auto_purchase_error
                else ""
            )
            text = (
                f"<b>Баланс пополнен на {int(amount_rub)} ₽</b>\n\n"
                f"Деньги на счёте, тариф не подключился сам.{err_line}\n\n"
                f"Баланс: <b>{bal_summary}</b>"
            )
        else:
            text = f"{texts.TOPUP_CREDITED_NOTICE}\n\nБаланс: <b>{bal_summary}</b>"
        blocks = build_topup_rich_blocks(
            amount_rub=int(amount_rub),
            real_available=real_available,
            bonus_available=bonus_available,
            debt_rub=debt_rub,
            auto_purchase_error=str(auto_purchase_error) if auto_purchase_error else None,
            auto_purchase_failed=is_ap_error,
        )
        return text, blocks, is_ap_error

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
    expiry_line = (
        f"\nДействует до: <b>{format_datetime_msk(expires_at, '%d.%m.%Y %H:%M МСК')}</b>"
        if expires_at is not None
        else ""
    )
    text = texts.PAYMENT_PURCHASE_SUCCESS_CARD.format(
        operation_title=operation,
        tariff_name=tariff_name,
        duration_text=duration_text,
        expiry_line=expiry_line,
        charged=int(amount_rub),
        balance_summary=bal_summary,
    )
    blocks = build_purchase_rich_blocks(
        operation_title=operation,
        tariff_name=tariff_name,
        duration_text=duration_text,
        expires_at=expires_at,
        charged_rub=int(amount_rub),
        real_available=real_available,
        bonus_available=bonus_available,
        debt_rub=debt_rub,
    )
    return text, blocks, False


def _build_credit_push_keyboard(effective_service_type: str):
    """Build Mini App deep-link keyboard matching credit push content."""
    if effective_service_type == "topup":
        return get_action_notification_keyboard(texts.BTN_OPEN_TARIFFS, tab="tariffs")
    return get_action_notification_keyboard(texts.BTN_MINIAPP_CONNECT, tab="connect")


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
            effective_service = str(ap_summary.get("service_type") or "standard")
            raw_charged = ap_summary.get("charged_rub")
            sub_expires_at = await _load_sub_expires_at(session, user.id, effective_service)
            text, rich_blocks, is_ap_error = _build_credit_push_payload(
                effective_service,
                device_limit=ap_summary.get("device_limit"),
                is_tariff_change=False,
                operation_kind=ap_summary.get("operation"),
                traffic_bytes=int(ap_summary.get("traffic_bytes") or 0),
                duration_days=int(ap_summary.get("duration_days") or 0),
                expires_at=sub_expires_at,
                amount_rub=raw_charged if raw_charged is not None else (order.amount_rub or 0),
                real_available=int(balance.real_available),
                bonus_available=int(balance.bonus_available),
                debt_rub=int(balance.debt),
            )
        else:
            effective_service = order.service_type
            sub_expires_at = await _load_sub_expires_at(session, user.id, effective_service)
            text, rich_blocks, is_ap_error = _build_credit_push_payload(
                order.service_type,
                device_limit=order.device_limit,
                is_tariff_change=bool(meta.get("is_tariff_change")),
                operation_kind=meta.get("operation"),
                traffic_bytes=order.traffic_bytes or 0,
                duration_days=order.duration_days or 0,
                expires_at=sub_expires_at,
                amount_rub=order.amount_rub or 0,
                real_available=int(balance.real_available),
                bonus_available=int(balance.bonus_available),
                debt_rub=int(balance.debt),
                auto_purchase_status=str(ap_status) if ap_status else None,
                auto_purchase_error=(
                    str(meta.get("auto_purchase_error"))
                    if meta.get("auto_purchase_error")
                    else None
                ),
            )
        sent_id = await send_rich_or_html(
            bot,
            user.telegram_id,
            banner_name=None,
            blocks=rich_blocks,
            fallback_html=text,
            fallback_markup=_build_credit_push_keyboard(effective_service),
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
    debt_rub: int = 0,
) -> NotifyResult:
    """Compact proactive push for a credited order (no DB access).

    Uses only the worker-allowed presentation adapters (``bot.texts``,
    ``bot.keyboards``) plus ``utils.telegram`` delivery.
    Returns True only when Telegram accepted the message.
    """
    try:
        text, rich_blocks, is_ap_error = _build_credit_push_payload(
            service_type,
            device_limit=fields["device_limit"],
            is_tariff_change=bool(fields["is_tariff_change"]),
            operation_kind=fields.get("operation"),
            traffic_bytes=int(fields.get("traffic_bytes") or 0),
            duration_days=fields["duration_days"],
            expires_at=fields.get("expires_at"),
            amount_rub=fields["amount_rub"],
            real_available=real_available,
            bonus_available=bonus_available,
            debt_rub=debt_rub,
            auto_purchase_status=fields.get("auto_purchase_status"),
            auto_purchase_error=fields.get("auto_purchase_error"),
        )
        sent_id = await send_rich_or_html(
            bot,
            telegram_id,
            banner_name=None,
            blocks=rich_blocks,
            fallback_html=text,
            fallback_markup=_build_credit_push_keyboard(service_type),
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

        rich_blocks = build_referral_bonus_rich_blocks(
            bonus_rub=bonus,
            rate_pct=rate_pct,
            bonus_balance=bonus_balance,
            tier_name=new_tier_name if tier_upgraded else None,
            new_rate_pct=new_rate_pct if tier_upgraded else None,
        )
        sent_id = await send_rich_or_html(
            bot,
            referrer["telegram_id"],
            banner_name=None,
            blocks=rich_blocks,
            fallback_html=text,
            fallback_markup=get_referral_bonus_keyboard(),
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
            owner.get("debt_rub", 0),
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
                            sub_expires_at = await _load_sub_expires_at(session, user.id, effective_service)
                            fields_dict = {
                                "id": order.id,
                                "amount_rub": raw_charged if raw_charged is not None else (order.amount_rub or 0),
                                "duration_days": int(ap_summary.get("duration_days") or 0),
                                "expires_at": sub_expires_at,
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
                            sub_expires_at = await _load_sub_expires_at(session, user.id, effective_service)
                            fields_dict = {
                                "id": order.id,
                                "amount_rub": order.amount_rub or 0,
                                "duration_days": int(order.duration_days or 0),
                                "expires_at": sub_expires_at,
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
                            "debt_rub": int(balance.debt),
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


async def send_rich_refund_admin_alert(
    bot,
    *,
    refund_alert_info: dict,
    request_id: str = "refund",
) -> None:
    """Send an unmissable, context-rich Telegram alert to ADMIN_IDS for any YooKassa refund."""
    if not bot or not refund_alert_info:
        return
    try:
        from database.models import VlessSubscription, WhiteInternetSubscription

        order_id = refund_alert_info.get("order_id")
        user_id = refund_alert_info.get("user_id")
        service_type = str(refund_alert_info.get("service_type") or "unknown")
        status = str(refund_alert_info.get("status") or "unknown")
        order_amount_rub = refund_alert_info.get("order_amount_rub")
        refunded_amount_rub = refund_alert_info.get("refunded_amount_rub")
        payment_id = refund_alert_info.get("payment_id") or ""
        refund_id = refund_alert_info.get("refund_id") or ""
        order_not_found = bool(refund_alert_info.get("order_not_found"))
        extra_note = str(refund_alert_info.get("note") or "").strip()

        user_line = f"#{user_id}" if user_id is not None else "не найден"
        balance_line = "—"
        std_line = "нет"
        wi_line = "нет"
        ref_line = None

        if user_id is not None:
            try:
                async with session_scope() as session:
                    usr = await session.get(User, int(user_id))
                    if usr is not None:
                        uname = f"@{usr.username}" if usr.username else (usr.first_name or "без имени")
                        user_line = (
                            f"{html.escape(uname)} | TG: <code>{usr.telegram_id}</code> | "
                            f"<code>#{usr.id}</code>"
                        )
                    bal = await get_account_balance(session, user_id=int(user_id))
                    debt_suffix = f" | долг: <b>{int(bal.debt)} ₽</b>" if bal.debt > 0 else ""
                    balance_line = (
                        f"real: <b>{int(bal.real_available)} ₽</b> | "
                        f"bonus: <b>{int(bal.bonus_available)} ₽</b>{debt_suffix}"
                    )

                    now = now_utc()
                    vless_sub = await session.scalar(
                        select(VlessSubscription).where(VlessSubscription.user_id == int(user_id))
                    )
                    if vless_sub and vless_sub.expires_at:
                        exp_str = format_datetime_msk(vless_sub.expires_at, "%d.%m.%Y %H:%M МСК")
                        state_lbl = "активен" if vless_sub.expires_at > now else "истёк"
                        std_line = f"{state_lbl}, до {exp_str} ({vless_sub.device_limit or 0} устр.)"

                    wi_sub = await session.scalar(
                        select(WhiteInternetSubscription)
                        .where(WhiteInternetSubscription.user_id == int(user_id))
                        .order_by(WhiteInternetSubscription.id.desc())
                        .limit(1)
                    )
                    if wi_sub:
                        exp_str = format_datetime_msk(wi_sub.expires_at, "%d.%m.%Y %H:%M МСК") if wi_sub.expires_at else "—"
                        total_b = (wi_sub.base_traffic_bytes or 0) + (wi_sub.extra_traffic_bytes or 0)
                        used_b = max(0, (wi_sub.traffic_used_bytes or 0) - (wi_sub.traffic_overage_bytes or 0))
                        rem_gb = max(0, total_b - used_b) / (1024**3)
                        tot_gb = total_b / (1024**3)
                        wi_line = (
                            f"{html.escape(str(wi_sub.status))}, до {exp_str} "
                            f"({wi_sub.device_limit or 0} устр., {rem_gb:.1f}/{tot_gb:.1f} ГБ)"
                        )

                    if order_id:
                        from sqlalchemy import or_

                        ref_entry = await session.scalar(
                            select(AccountLedgerEntry)
                            .where(
                                AccountLedgerEntry.entry_type == "admin_adjustment",
                                AccountLedgerEntry.metadata_["source"].astext == "referral_bonus",
                                or_(
                                    AccountLedgerEntry.metadata_["topup_order_id"].astext == str(order_id),
                                    AccountLedgerEntry.metadata_["order_id"].astext == str(order_id),
                                ),
                            )
                            .limit(1)
                        )
                        if ref_entry is not None:
                            ref_line = (
                                f"начислено <b>+{int(ref_entry.amount)} ₽</b> "
                                f"рефереру <code>#{ref_entry.user_id}</code> (не списывалось авто)"
                            )
            except Exception as ctx_exc:
                logger.warning("[%s] Failed to load refund alert DB context: %s", request_id, ctx_exc)

        service_labels = {
            "standard": "Стандарт",
            "white_internet": "Белый интернет",
            "topup": "Пополнение",
        }
        svc_label = service_labels.get(service_type, service_type)
        ap_target = refund_alert_info.get("auto_purchase_target")
        if ap_target:
            svc_label = f"{svc_label} -> {service_labels.get(str(ap_target), str(ap_target))}"

        if order_not_found:
            status_label = "Заказ НЕ найден в БД!"
        elif status == "partially_refunded":
            status_label = "Частичный возврат"
        elif refund_alert_info.get("refund_received_on_canceled"):
            status_label = "Возврат по отменённому заказу"
        elif refund_alert_info.get("refunded_during_pending"):
            status_label = "Возврат по pending-заказу"
        else:
            status_label = "Полный возврат"

        lines = [
            "💸 <b>Возврат ЮKassa — требуется ручное решение</b>",
            f"<b>Статус:</b> {html.escape(status_label)}",
            f"<b>Пользователь:</b> {user_line}",
            f"<b>Заказ:</b> <code>{html.escape(str(order_id or '—'))}</code> ({html.escape(svc_label)})",
        ]
        if order_amount_rub is not None:
            lines.append(
                f"<b>Сумма:</b> возврат <b>{html.escape(str(refunded_amount_rub or order_amount_rub))} ₽</b> "
                f"из <b>{html.escape(str(order_amount_rub))} ₽</b>"
            )
        elif refunded_amount_rub is not None:
            lines.append(f"<b>Сумма возврата:</b> <b>{html.escape(str(refunded_amount_rub))} ₽</b>")
        if payment_id:
            lines.append(f"<b>Payment ID:</b> <code>{html.escape(str(payment_id))}</code>")
        if refund_id:
            lines.append(f"<b>Refund ID:</b> <code>{html.escape(str(refund_id))}</code>")
        lines.append(f"<b>Баланс:</b> {balance_line}")
        lines.append(f"<b>Стандарт:</b> {std_line}")
        lines.append(f"<b>БИ:</b> {wi_line}")
        if ref_line:
            lines.append(f"<b>Реф. бонус:</b> {ref_line}")
        if extra_note:
            lines.append(f"<b>Детали:</b> <code>{html.escape(extra_note)}</code>")
        lines.append(
            "\n<i>Доступ и баланс НЕ изменялись автоматически. "
            "Откройте карточку пользователя или заказ для ручного решения.</i>"
        )
        lines.append("<i>Проверьте аннулирование чека в «Мой налог».</i>")

        refund_text = "\n".join(lines)
        query_val = str(order_id or payment_id or refund_id or "")
        reply_markup = get_admin_refund_alert_keyboard(
            int(user_id) if user_id is not None else None,
            order_query=query_val,
        )
        for aid in get_settings().ADMIN_IDS:
            try:
                await safe_send_message(
                    bot,
                    aid,
                    refund_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            except Exception as exc:
                logger.warning("Failed to send refund notice to admin %s: %s", aid, exc)
    except Exception as exc:
        logger.warning("[%s] Failed to send rich refund admin notice: %s", request_id, exc)


async def dispatch_yookassa_notifications(
    bot,
    *,
    request_id: str,
    order,
    notify_order_info,
    admin_alert_info,
    refund_alert_info,
) -> None:
    """Deliver immediate credit push, manual-review admin alert, and rich refund alert."""
    if not bot:
        return
    if notify_order_info:
        n_order_id, n_user_id = notify_order_info
        try:
            async with session_scope() as notify_session:
                loaded_order = await notify_session.scalar(
                    select(Order)
                    .where(Order.id == n_order_id)
                    .with_for_update(skip_locked=True)
                )
                db_order = loaded_order if isinstance(loaded_order, Order) else None
                if db_order is not None and not is_notify_pending(db_order):
                    db_order = None
                loaded_user = (
                    await notify_session.get(User, n_user_id)
                    if db_order is not None
                    else None
                )
                db_user = loaded_user if isinstance(loaded_user, User) else None
                if db_order and db_user:
                    delivered = await notify_order_credited(
                        bot, notify_session, db_order, db_user
                    )
                    if delivered:
                        mark_notified(db_order)
                        if order is not None:
                            mark_notified(order)
                        await notify_session.flush()
        except Exception as exc:
            logger.warning(
                "[%s] Could not deliver immediate credit notification for order %s: %s",
                request_id,
                n_order_id,
                exc,
            )

    if admin_alert_info:
        try:
            admin_ids = get_settings().ADMIN_IDS
            alert_text = texts.ADMIN_ALERT_ORDER_REQUIRES_MANUAL_REVIEW.format(
                order_id=html.escape(str(admin_alert_info["order_id"])),
                amount_rub=html.escape(str(admin_alert_info["amount_rub"])),
                mismatch=html.escape(str(admin_alert_info["mismatch"])),
            )
            reply_markup = get_admin_finances_keyboard(str(admin_alert_info["order_id"]))
            for aid in admin_ids:
                try:
                    await safe_send_message(
                        bot,
                        aid,
                        alert_text,
                        reply_markup=reply_markup,
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning("Failed to send manual review alert to admin %s: %s", aid, exc)
        except Exception as exc:
            logger.warning("[%s] Failed to send admin alerts: %s", request_id, exc)

    if refund_alert_info:
        await send_rich_refund_admin_alert(
            bot,
            refund_alert_info=refund_alert_info,
            request_id=request_id,
        )
