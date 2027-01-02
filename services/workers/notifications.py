import asyncio
import logging
import math
import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup
from cachetools import TTLCache
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.keyboards.notifications import (
    get_action_notification_keyboard,
    get_autorenew_failed_keyboard,
    get_post_expiry_keyboard,
    get_pre_expiry_autorenew_ok_keyboard,
    get_pre_expiry_keyboard,
)
from bot.keyboards.rich_notifications import (
    build_autorenew_failed_rich_blocks,
    build_autorenewed_rich_blocks,
    build_expired_rich_blocks,
    build_pre_expiry_rich_blocks,
)
from bot.keyboards.rich_ui import format_balance_summary, send_rich_or_html
from bot.texts import (
    NOTIFY_AUTORENEW_INSUFFICIENT_FUNDS,
)
from bot.texts.runtime.notifications import (
    NOTIFY_1D,
    NOTIFY_2H,
    NOTIFY_3D,
    NOTIFY_AUTORENEW_STATUS_OFF,
    NOTIFY_AUTORENEW_STATUS_ON_GENERIC,
    NOTIFY_AUTORENEW_STATUS_ON_OK,
    NOTIFY_AUTORENEW_STATUS_ON_SHORTFALL,
    NOTIFY_AUTORENEW_STATUS_PAUSED,
    NOTIFY_EXPIRED,
    NOTIFY_STANDARD_AUTORENEWED,
    NOTIFY_WI_AUTORENEWED,
    TIME_DAYS_HOURS_FORMAT,
    TIME_HOURS_MINUTES_FORMAT,
    TIME_SOON_LABEL,
)
from config.constants import (
    MIN_TOPUP_RUB,
    NOTIFICATION_INTERVAL,
    WORKER_ERROR_SLEEP_INTERVAL,
)
from database.connection import session_scope
from database.models import Order, User, VlessSubscription
from services.ny_event_service import maybe_send_ny_event_launch_notifications
from utils.datetime_helpers import format_datetime_msk, is_permanent_subscription, now_utc
from utils.rate_limiter import transactional_send_limiter
from utils.telegram import is_terminal_telegram_error

logger = logging.getLogger(__name__)

MAX_RETRY_COUNT = 4
NOTIFICATION_CHECK_INTERVAL = max(NOTIFICATION_INTERVAL, 900)
BACKOFF_BASE_INTERVAL = NOTIFICATION_CHECK_INTERVAL
NOTIFICATION_BATCH_SIZE = 20
NOTIFICATION_START_DELAY = 30.0

_last_notification_type: TTLCache[int, str] = TTLCache(
    maxsize=2000,
    ttl=86400,
)
_autorenew_fail_notified: TTLCache[tuple[str, int], str] = TTLCache(
    maxsize=2000,
    ttl=86400 * 2,
)
_AUTORENEW_BACKOFF_STEPS = (900, 3600, 10800, 21600)
_AUTORENEW_MAX_ATTEMPTS = 3
_autorenew_retry_state: TTLCache[tuple[str, int, int], tuple[int, float]] = TTLCache(
    maxsize=2000,
    ttl=86400 * 2,
)


def _should_skip_autorenew_retry(retry_key: tuple[str, int, int]) -> bool:
    retry_state = _autorenew_retry_state.get(retry_key)
    if retry_state is None:
        return False
    attempts, next_retry_at = retry_state
    return attempts >= _AUTORENEW_MAX_ATTEMPTS or time.monotonic() < next_retry_at


def _record_autorenew_failure(retry_key: tuple[str, int, int]) -> int:
    prev_attempts, _ = _autorenew_retry_state.get(retry_key, (0, 0.0))
    attempts = prev_attempts + 1
    delay = _AUTORENEW_BACKOFF_STEPS[
        min(attempts - 1, len(_AUTORENEW_BACKOFF_STEPS) - 1)
    ]
    _autorenew_retry_state[retry_key] = (attempts, time.monotonic() + delay)
    return attempts


def _get_backoff_delay(retry_count: int) -> int:
    capped = min(retry_count, MAX_RETRY_COUNT)
    return BACKOFF_BASE_INTERVAL * (2**capped)


def _format_countdown(delta: timedelta) -> str:
    if delta.total_seconds() <= 0:
        return TIME_SOON_LABEL

    days = delta.days
    hours = delta.seconds // 3600

    if days > 0:
        return TIME_DAYS_HOURS_FORMAT.format(days=days, hours=hours)

    minutes = (delta.seconds % 3600) // 60

    return TIME_HOURS_MINUTES_FORMAT.format(hours=hours, minutes=minutes)


def _maybe_reset_retry_on_type_change(
    user: User,
    notification_type: str,
    vless_sub: VlessSubscription | None = None,
) -> None:
    last_type = _last_notification_type.get(user.id)
    if last_type is None:
        last_type = _infer_last_notification_type(vless_sub)

    if last_type and last_type != notification_type:
        user.notification_retry_count = 0
        user.last_notification_attempt = None

    _last_notification_type[user.id] = notification_type


def _infer_last_notification_type(vless_sub: VlessSubscription | None) -> str | None:
    if vless_sub is None:
        return None
    if vless_sub.notified_expired:
        return "expired"
    if vless_sub.notified_2h:
        return "2h"
    if vless_sub.notified_1d:
        return "1d"
    if vless_sub.notified_3d:
        return "3d"
    return None


async def subscription_notifications_loop(
    bot: Bot,
    shutdown_event: asyncio.Event,
):
    try:
        await asyncio.wait_for(
            shutdown_event.wait(),
            timeout=NOTIFICATION_START_DELAY,
        )

        logger.info("Notifications worker stopped during start delay (shutdown)")

        return

    except asyncio.TimeoutError:
        pass

    while not shutdown_event.is_set():
        try:
            current_time = now_utc()

            await _process_auto_renewals(
                bot,
                current_time,
            )

            await _send_pre_expiry_notifications(
                bot,
                current_time,
            )

            await _send_post_expiry_notifications(
                bot,
                current_time,
            )

            await _send_white_internet_notifications(
                bot,
                current_time,
            )

            await maybe_send_ny_event_launch_notifications(
                bot,
                current_time,
                shutdown_event=shutdown_event,
            )

        except asyncio.CancelledError:
            logger.info("Notifications worker cancelled")
            break

        except Exception as e:
            logger.error(
                "Критическая ошибка в цикле уведомлений: %s",
                e,
                exc_info=True,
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
                timeout=NOTIFICATION_CHECK_INTERVAL,
            )

            break

        except asyncio.TimeoutError:
            continue

    logger.info("Notifications worker stopped gracefully")


async def _send_autorenew_notice(
    bot: Bot,
    telegram_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    rich_blocks: list[Any] | None = None,
) -> None:
    try:
        await transactional_send_limiter.acquire()
        fallback_kb = reply_markup or get_action_notification_keyboard("Открыть кабинет", tab="connect")
        await send_rich_or_html(
            bot,
            telegram_id,
            banner_name=None,
            blocks=rich_blocks or [],
            fallback_html=text,
            fallback_markup=fallback_kb,
            raise_forbidden=True,
        )
    except Exception as exc:
        if is_terminal_telegram_error(exc):
            async with session_scope() as session:
                u = await session.scalar(select(User).where(User.telegram_id == telegram_id))
                if u:
                    u.is_bot_blocked = True
        else:
            logger.warning("Failed to send auto-renew notice to %s: %s", telegram_id, exc)


async def _has_active_pending_order(
    session: AsyncSession,
    user_id: int,
    service_type: str,
    current_time: datetime,
) -> bool:
    """Return True if the user has an active non-expired pending external order for service_type."""
    pending_cutoff = current_time - timedelta(hours=24)
    pending_id = await session.scalar(
        select(Order.id)
        .where(
            Order.user_id == user_id,
            or_(
                Order.service_type == service_type,
                and_(
                    Order.service_type == "topup",
                    Order.metadata_["auto_purchase"]["service_type"].astext == service_type,
                ),
            ),
            Order.status == "pending",
            Order.payment_method != "wallet",
            or_(
                Order.expires_at > current_time,
                and_(
                    Order.expires_at.is_(None),
                    Order.created_at > pending_cutoff,
                ),
            ),
        )
        .limit(1)
    )
    return pending_id is not None


def _compute_autorenew_shortfall(
    due_rub: int | Decimal,
    available: int | Decimal,
    debt: int | Decimal,
    *,
    bonus_position: int | Decimal = 0,
) -> tuple[int, int, str]:
    """Return (shortfall_rub, suggested_topup_rub, debt_part) for insufficient-balance alerts."""
    due_dec = Decimal(str(due_rub or 0))
    avail_dec = max(Decimal("0"), Decimal(str(available or 0)))
    debt_dec = max(Decimal("0"), Decimal(str(debt or 0)))
    if debt_dec > 0:
        bonus_pos = max(Decimal("0"), Decimal(str(bonus_position or 0)))
        missing_dec = max(debt_dec, debt_dec + due_dec - bonus_pos)
    else:
        missing_dec = max(Decimal("0"), due_dec - avail_dec)
    shortfall_rub = max(1, int(math.ceil(missing_dec))) if missing_dec > 0 else 0
    topup_amount = max(int(MIN_TOPUP_RUB), shortfall_rub) if shortfall_rub > 0 else int(MIN_TOPUP_RUB)
    debt_rub = int(math.ceil(debt_dec)) if debt_dec > 0 else 0
    debt_part = f", задолженность {debt_rub} ₽" if debt_rub > 0 else ""
    return shortfall_rub, topup_amount, debt_part


async def _build_pre_expiry_autorenew_addon(
    session: AsyncSession,
    user: User,
    *,
    service: str,
    auto_renew_enabled: bool,
    vless_sub: VlessSubscription | None = None,
    wi_sub=None,
) -> tuple[str, InlineKeyboardMarkup, dict[str, Any]]:
    """Build auto-renew status suffix, fallback CTA keyboard, and RichMessage metadata."""
    from bot import texts

    if not auto_renew_enabled:
        return (
            NOTIFY_AUTORENEW_STATUS_OFF,
            get_pre_expiry_keyboard(),
            {
                "autorenew_label": "Выключено",
                "cta_text": texts.BTN_RENEW_ACCESS,
                "cta_topup_amount": None,
                "balance_line": None,
                "note_text": None,
            },
        )

    if user.financial_hold:
        return (
            NOTIFY_AUTORENEW_STATUS_PAUSED,
            get_pre_expiry_keyboard(),
            {
                "autorenew_label": "Приостановлено",
                "cta_text": texts.BTN_RENEW_ACCESS,
                "cta_topup_amount": None,
                "balance_line": None,
                "note_text": "Продлите доступ вручную или обратитесь в поддержку.",
            },
        )

    if service == "standard" and vless_sub is not None and not getattr(vless_sub, "is_active", True):
        return (
            NOTIFY_AUTORENEW_STATUS_PAUSED,
            get_pre_expiry_keyboard(),
            {
                "autorenew_label": "Приостановлено",
                "cta_text": texts.BTN_RENEW_ACCESS,
                "cta_topup_amount": None,
                "balance_line": None,
                "note_text": None,
            },
        )

    try:
        from config.constants import REFERRAL_WELCOME_DISCOUNT_PERCENT
        from config.enums import WhiteInternetStatus
        from config.tariffs import calculate_wi_tier_price
        from database.models import WhiteInternetSubscription
        from database.repositories.account_ledger_repo import get_account_balance
        from database.repositories.users_repo import is_eligible_for_referral_first_discount
        from services.order_service import OrderService
        from services.promo_discount import (
            calculate_effective_discount,
            load_promo_discount_config,
        )
        from services.subscription import SubscriptionService
        from services.white_internet_service import is_wi_active_period

        now_dt = now_utc()
        promo_cfg = await load_promo_discount_config(session, now=now_dt)
        promo_pct = int(promo_cfg["percent"]) if promo_cfg.get("active") else 0
        welcome_eligible = await is_eligible_for_referral_first_discount(session, user.id)
        welcome_pct_val = int(REFERRAL_WELCOME_DISCOUNT_PERCENT * 100) if welcome_eligible else 0
        welcome_used_by_wi = False

        # In _process_auto_renewals WI runs first, so when both WI (inactive period)
        # and Standard compete in the same window, only WI receives the one-time welcome discount.
        competing_wi = None
        if service == "standard" and vless_sub is not None:
            competing_wi = await session.scalar(
                select(WhiteInternetSubscription)
                .where(
                    WhiteInternetSubscription.user_id == user.id,
                    WhiteInternetSubscription.status.in_((
                        WhiteInternetStatus.ACTIVE,
                        WhiteInternetStatus.EXHAUSTED,
                        WhiteInternetStatus.EXPIRED,
                    )),
                    WhiteInternetSubscription.auto_renew_enabled.is_(True),
                    WhiteInternetSubscription.expires_at.is_not(None),
                    WhiteInternetSubscription.expires_at > now_dt - timedelta(hours=24),
                    WhiteInternetSubscription.expires_at <= now_dt + timedelta(days=4),
                )
                .limit(1)
            )
            if competing_wi is not None and not is_wi_active_period(competing_wi, now_dt):
                welcome_used_by_wi = bool(welcome_eligible)

        due_rub: int | None = None
        if service == "white_internet" and wi_sub is not None:
            eff_limit = int(wi_sub.pending_device_limit or wi_sub.device_limit or 1)
            wi_base_due = calculate_wi_tier_price(eff_limit)
            wi_is_active_period = is_wi_active_period(wi_sub, now_dt)
            welcome_used_by_wi = bool(welcome_eligible and not wi_is_active_period)
            wi_eff_due, _, _, _, _ = calculate_effective_discount(
                wi_base_due,
                promo_pct=promo_pct,
                welcome_pct=welcome_pct_val if welcome_used_by_wi else 0,
            )
            due_rub = int(wi_eff_due)
        elif service == "standard" and vless_sub is not None:
            has_pending_downgrade = vless_sub.pending_device_limit is not None
            if has_pending_downgrade:
                std_limit = max(2, int(vless_sub.pending_device_limit))
            else:
                std_limit = max(2, await SubscriptionService.get_effective_device_limit(session, user))
            quote = await OrderService.quote_standard_change(
                session,
                user.id,
                std_limit,
                30,
                operation="renew",
                allow_early_downgrade=has_pending_downgrade,
                allow_welcome=not welcome_used_by_wi,
            )
            if not quote.get("blocked_reason") and quote.get("due_rub") is not None:
                due_rub = int(quote["due_rub"])

        if due_rub is None:
            return (
                NOTIFY_AUTORENEW_STATUS_ON_GENERIC,
                get_pre_expiry_keyboard(),
                {
                    "autorenew_label": "Включено",
                    "cta_text": texts.BTN_RENEW_ACCESS,
                    "cta_topup_amount": None,
                    "balance_line": None,
                    "note_text": None,
                },
            )

        effective_required_rub = due_rub
        if service == "standard":
            if competing_wi is not None:
                wi_lim = int(competing_wi.pending_device_limit or competing_wi.device_limit or 1)
                wi_comp_due, _, _, _, _ = calculate_effective_discount(
                    calculate_wi_tier_price(wi_lim),
                    promo_pct=promo_pct,
                    welcome_pct=welcome_pct_val if welcome_used_by_wi else 0,
                )
                effective_required_rub += int(wi_comp_due)
        elif service == "white_internet":
            competing_std = await session.scalar(
                select(VlessSubscription)
                .where(
                    VlessSubscription.user_id == user.id,
                    VlessSubscription.is_active.is_(True),
                    VlessSubscription.auto_renew_enabled.is_(True),
                    VlessSubscription.expires_at.is_not(None),
                    VlessSubscription.expires_at > now_dt - timedelta(hours=24),
                    VlessSubscription.expires_at <= now_dt + timedelta(days=4),
                )
                .limit(1)
            )
            if competing_std is not None and not is_permanent_subscription(competing_std.expires_at):
                std_pending = competing_std.pending_device_limit is not None
                std_lim = (
                    max(2, int(competing_std.pending_device_limit))
                    if std_pending
                    else max(2, await SubscriptionService.get_effective_device_limit(session, user))
                )
                std_quote = await OrderService.quote_standard_change(
                    session,
                    user.id,
                    std_lim,
                    30,
                    operation="renew",
                    allow_early_downgrade=std_pending,
                    allow_welcome=not welcome_used_by_wi,
                )
                if not std_quote.get("blocked_reason") and std_quote.get("due_rub") is not None:
                    effective_required_rub += int(std_quote["due_rub"])

        combined_note = " с учётом второй подписки" if effective_required_rub > due_rub else ""
        bal = await get_account_balance(session, user_id=user.id)
        avail_rub = max(0, int(bal.available))
        if bal.debt > 0 or bal.available < effective_required_rub:
            shortfall_rub, topup_amount, debt_part = _compute_autorenew_shortfall(
                effective_required_rub,
                bal.available,
                bal.debt,
                bonus_position=getattr(bal, "bonus_position", 0),
            )
            return (
                NOTIFY_AUTORENEW_STATUS_ON_SHORTFALL.format(
                    shortfall_rub=shortfall_rub,
                    due_rub=effective_required_rub,
                    combined_note=combined_note,
                    available_rub=avail_rub,
                    debt_part=debt_part,
                ),
                get_autorenew_failed_keyboard(topup_amount=topup_amount),
                {
                    "autorenew_label": "Включено (не хватает средств)",
                    "cta_text": f"Пополнить {int(topup_amount)}\u00a0₽",
                    "cta_topup_amount": int(topup_amount),
                    "balance_line": format_balance_summary(
                        int(bal.real_available), int(bal.bonus_available), int(bal.debt)
                    ),
                    "note_text": (
                        f"Не хватает {shortfall_rub}\u00a0₽ "
                        f"(нужно {effective_required_rub}\u00a0₽{combined_note})."
                    ),
                },
            )

        return (
            NOTIFY_AUTORENEW_STATUS_ON_OK.format(
                due_rub=effective_required_rub,
                combined_note=combined_note,
                available_rub=avail_rub,
            ),
            get_pre_expiry_autorenew_ok_keyboard(),
            {
                "autorenew_label": f"Включено ({effective_required_rub}\u00a0₽{combined_note})",
                "cta_text": texts.BTN_OPEN_TARIFFS,
                "cta_topup_amount": None,
                "balance_line": format_balance_summary(
                    int(bal.real_available), int(bal.bonus_available), int(bal.debt)
                ),
                "note_text": None,
            },
        )
    except Exception as exc:
        logger.warning(
            "Failed to build pre-expiry auto-renew addon for user_id=%s (%s): %s",
            user.id,
            service,
            exc,
        )
        return (
            NOTIFY_AUTORENEW_STATUS_ON_GENERIC,
            get_pre_expiry_keyboard(),
            {
                "autorenew_label": "Включено",
                "cta_text": texts.BTN_RENEW_ACCESS,
                "cta_topup_amount": None,
                "balance_line": None,
                "note_text": None,
            },
        )


async def _process_auto_renewals(bot: Bot, current_time: datetime) -> None:
    """Automatically renew White Internet (priority) and Standard subscriptions from wallet balance."""
    from config.constants import REFERRAL_WELCOME_DISCOUNT_PERCENT
    from config.enums import WhiteInternetStatus
    from config.tariffs import calculate_wi_tier_price
    from database.models import WhiteInternetSubscription
    from database.repositories.account_ledger_repo import get_account_balance
    from database.repositories.users_repo import is_eligible_for_referral_first_discount
    from services.order_service import OrderService, acquire_user_account_lock
    from services.promo_discount import (
        calculate_effective_discount,
        load_promo_discount_config,
    )
    from services.subscription import SubscriptionService
    from services.white_internet_service import is_wi_active_period

    window_start = current_time - timedelta(hours=24)
    window_end = current_time + timedelta(hours=24)

    # 1. White Internet auto-renewal (priority — 30 days at effective device_limit)
    last_wi_id = 0
    while True:
        async with session_scope() as session:
            wi_items = (
                await session.execute(
                    select(WhiteInternetSubscription.id, WhiteInternetSubscription.user_id)
                    .join(User, User.id == WhiteInternetSubscription.user_id)
                    .where(
                        WhiteInternetSubscription.id > last_wi_id,
                        WhiteInternetSubscription.auto_renew_enabled.is_(True),
                        WhiteInternetSubscription.status.in_([
                            WhiteInternetStatus.ACTIVE,
                            WhiteInternetStatus.EXHAUSTED,
                            WhiteInternetStatus.EXPIRED,
                        ]),
                        WhiteInternetSubscription.expires_at.is_not(None),
                        WhiteInternetSubscription.expires_at >= window_start,
                        WhiteInternetSubscription.expires_at <= window_end,
                        User.is_deleted.is_(False),
                        User.financial_hold.is_(False),
                    )
                    .order_by(WhiteInternetSubscription.id.asc())
                    .limit(200)
                )
            ).all()
        if not wi_items:
            break
        last_wi_id = wi_items[-1][0]

        for sid, uid in wi_items:
            push_tg_id: int | None = None
            push_text: str | None = None
            push_kb: InlineKeyboardMarkup | None = None
            push_blocks: list[Any] | None = None
            retry_key: tuple[str, int, int] | None = None
            try:
                async with session_scope() as session:
                    await acquire_user_account_lock(session, uid)
                    user = await session.scalar(
                        select(User).where(User.id == uid).with_for_update(skip_locked=True)
                    )
                    if user is None or user.is_deleted or user.financial_hold:
                        continue

                    sub = await session.scalar(
                        select(WhiteInternetSubscription)
                        .where(WhiteInternetSubscription.id == sid)
                        .with_for_update(skip_locked=True)
                    )
                    if (
                        sub is None
                        or not sub.auto_renew_enabled
                        or not sub.expires_at
                        or sub.expires_at < window_start
                        or sub.expires_at > window_end
                        or sub.status not in (
                            WhiteInternetStatus.ACTIVE,
                            WhiteInternetStatus.EXHAUSTED,
                            WhiteInternetStatus.EXPIRED,
                        )
                    ):
                        continue

                    retry_key = ("wi", user.id, int(sub.expires_at.timestamp()))
                    if _should_skip_autorenew_retry(retry_key):
                        continue

                    if await _has_active_pending_order(session, user.id, "white_internet", current_time):
                        continue

                    eff_limit = int(sub.pending_device_limit or sub.device_limit or 1)
                    promo_cfg = await load_promo_discount_config(session, now=current_time)
                    promo_pct = int(promo_cfg["percent"]) if promo_cfg.get("active") else 0
                    wi_is_active_period = is_wi_active_period(sub, current_time)
                    wi_welcome_pct = (
                        int(REFERRAL_WELCOME_DISCOUNT_PERCENT * 100)
                        if (not wi_is_active_period)
                        and await is_eligible_for_referral_first_discount(session, user.id)
                        else 0
                    )
                    due_rub, _, _, _, _ = calculate_effective_discount(
                        calculate_wi_tier_price(eff_limit),
                        promo_pct=promo_pct,
                        welcome_pct=wi_welcome_pct,
                    )
                    bal = await get_account_balance(
                        session, user_id=user.id, for_update=True, locked_user=user
                    )
                    if bal.debt > 0 or bal.available < due_rub:
                        cycle_key = sub.expires_at.strftime("%Y-%m-%d") if sub.expires_at else ""
                        cache_key = ("wi", user.id)
                        if _autorenew_fail_notified.get(cache_key) != cycle_key and not user.is_bot_blocked:
                            _autorenew_fail_notified[cache_key] = cycle_key
                            shortfall_rub, topup_amount, debt_part = _compute_autorenew_shortfall(
                                due_rub,
                                bal.available,
                                bal.debt,
                                bonus_position=getattr(bal, "bonus_position", 0),
                            )
                            push_tg_id = user.telegram_id
                            push_text = NOTIFY_AUTORENEW_INSUFFICIENT_FUNDS.format(
                                service="Белый интернет",
                                due_rub=int(due_rub),
                                available_rub=max(0, int(bal.available)),
                                debt_part=debt_part,
                                shortfall_rub=shortfall_rub,
                            )
                            push_blocks = build_autorenew_failed_rich_blocks(
                                service_name="Белый интернет",
                                due_rub=int(due_rub),
                                available_rub=max(0, int(bal.available)),
                                shortfall_rub=shortfall_rub,
                                topup_amount=topup_amount,
                                debt_part=debt_part,
                            )
                            push_kb = get_autorenew_failed_keyboard(topup_amount=topup_amount)
                    elif sub.pending_device_limit is not None and sub.expires_at > current_time:
                        # Do NOT cut paid device slots 24h early when a deferred downgrade is scheduled:
                        # warn about insufficient balance above, but wait until expires_at to charge.
                        continue
                    else:
                        wi_idem_key = f"wi_autorenew:{user.id}:{int(sub.expires_at.timestamp())}"
                        res = await OrderService.checkout_order(
                            session,
                            user_id=user.id,
                            service_type="white_internet",
                            device_limit=eff_limit,
                            operation="renew",
                            use_balance=True,
                            allow_early_downgrade=True,
                            idempotency_key=wi_idem_key,
                            promo_ref_time=current_time,
                        )
                        if res.get("status") == "paid":
                            _autorenew_retry_state.pop(retry_key, None)
                            if not res.get("idempotent") and not user.is_bot_blocked:
                                await session.refresh(sub)
                                push_tg_id = user.telegram_id
                                charged_val = int(res.get("charged_balance", int(due_rub)))
                                push_text = NOTIFY_WI_AUTORENEWED.format(
                                    amount=charged_val,
                                    devices=eff_limit,
                                    date=format_datetime_msk(sub.expires_at, "%d.%m.%Y %H:%M МСК") if sub.expires_at else "—",
                                )
                                push_blocks = build_autorenewed_rich_blocks(
                                    service_name="Белый интернет",
                                    devices=eff_limit,
                                    amount_rub=charged_val,
                                    expires_at=sub.expires_at,
                                )
            except Exception as exc:
                if retry_key is not None:
                    attempts = _record_autorenew_failure(retry_key)
                    logger.warning(
                        "WI auto-renew failed for sub_id=%s (attempt %d/%d): %s",
                        sid,
                        attempts,
                        _AUTORENEW_MAX_ATTEMPTS,
                        exc,
                    )
                else:
                    logger.warning("WI auto-renew failed for sub_id=%s: %s", sid, exc)
                continue

            if push_tg_id and push_text:
                await _send_autorenew_notice(bot, push_tg_id, push_text, reply_markup=push_kb, rich_blocks=push_blocks)

        if len(wi_items) < 200:
            break

    # 2. Standard subscription auto-renewal (30 days at current device_limit)
    last_std_id = 0
    while True:
        async with session_scope() as session:
            std_ids = list(
                (
                    await session.execute(
                        select(User.id)
                        .join(VlessSubscription, VlessSubscription.user_id == User.id)
                        .where(
                            User.id > last_std_id,
                            VlessSubscription.is_active.is_(True),
                            VlessSubscription.auto_renew_enabled.is_(True),
                            User.is_deleted.is_(False),
                            User.financial_hold.is_(False),
                            VlessSubscription.expires_at.is_not(None),
                            VlessSubscription.expires_at >= window_start,
                            VlessSubscription.expires_at <= window_end,
                        )
                        .order_by(User.id.asc())
                        .limit(200)
                    )
                ).scalars().all()
            )
        if not std_ids:
            break
        last_std_id = std_ids[-1]

        for uid in std_ids:
            push_tg_id = None
            push_text = None
            push_kb = None
            push_blocks = None
            std_retry_key: tuple[str, int, int] | None = None
            try:
                async with session_scope() as session:
                    await acquire_user_account_lock(session, uid)
                    user = await session.scalar(
                        select(User).where(User.id == uid).with_for_update(skip_locked=True)
                    )
                    vless_sub = await session.scalar(
                        select(VlessSubscription)
                        .where(VlessSubscription.user_id == uid)
                        .with_for_update(skip_locked=True)
                    )
                    if (
                        user is None
                        or vless_sub is None
                        or not vless_sub.is_active
                        or not vless_sub.auto_renew_enabled
                        or user.is_deleted
                        or user.financial_hold
                        or not vless_sub.expires_at
                        or is_permanent_subscription(vless_sub.expires_at)
                        or vless_sub.expires_at < window_start
                        or vless_sub.expires_at > window_end
                    ):
                        continue

                    std_retry_key = ("std", user.id, int(vless_sub.expires_at.timestamp()))
                    if _should_skip_autorenew_retry(std_retry_key):
                        continue

                    if await _has_active_pending_order(session, user.id, "standard", current_time):
                        continue

                    has_pending_downgrade = vless_sub.pending_device_limit is not None
                    has_due_downgrade = bool(
                        has_pending_downgrade
                        and vless_sub.expires_at <= current_time
                    )
                    if has_pending_downgrade:
                        std_limit = max(2, int(vless_sub.pending_device_limit))
                    else:
                        std_limit = max(2, await SubscriptionService.get_effective_device_limit(session, user))

                    quote = await OrderService.quote_standard_change(
                        session,
                        user.id,
                        std_limit,
                        30,
                        operation="renew",
                        allow_early_downgrade=has_pending_downgrade,
                        promo_ref_time=current_time,
                    )
                    if quote.get("blocked_reason"):
                        logger.info(
                            "Standard auto-renew skipped for user_id=%s: %s",
                            user.id,
                            quote.get("blocked_reason"),
                        )
                        continue
                    due_rub = int(quote["due_rub"])
                    bal = await get_account_balance(
                        session, user_id=user.id, for_update=True, locked_user=user
                    )
                    if bal.debt > 0 or bal.available < due_rub:
                        cycle_key = vless_sub.expires_at.strftime("%Y-%m-%d") if vless_sub.expires_at else ""
                        cache_key = ("std", user.id)
                        if _autorenew_fail_notified.get(cache_key) != cycle_key and not user.is_bot_blocked:
                            _autorenew_fail_notified[cache_key] = cycle_key
                            shortfall_rub, topup_amount, debt_part = _compute_autorenew_shortfall(
                                due_rub,
                                bal.available,
                                bal.debt,
                                bonus_position=getattr(bal, "bonus_position", 0),
                            )
                            push_tg_id = user.telegram_id
                            push_text = NOTIFY_AUTORENEW_INSUFFICIENT_FUNDS.format(
                                service="Стандарт",
                                due_rub=due_rub,
                                available_rub=max(0, int(bal.available)),
                                debt_part=debt_part,
                                shortfall_rub=shortfall_rub,
                            )
                            push_blocks = build_autorenew_failed_rich_blocks(
                                service_name="Стандарт",
                                due_rub=due_rub,
                                available_rub=max(0, int(bal.available)),
                                shortfall_rub=shortfall_rub,
                                topup_amount=topup_amount,
                                debt_part=debt_part,
                            )
                            push_kb = get_autorenew_failed_keyboard(topup_amount=topup_amount)
                    elif has_pending_downgrade and vless_sub.expires_at > current_time:
                        # Do NOT cut paid device slots 24h early when a deferred downgrade is scheduled:
                        # warn about insufficient balance above, but wait until expires_at to charge.
                        continue
                    else:
                        idem_key = f"std_autorenew:{user.id}:{int(vless_sub.expires_at.timestamp())}"
                        res = await OrderService.checkout_order(
                            session,
                            user_id=user.id,
                            service_type="standard",
                            device_limit=std_limit,
                            duration_days=30,
                            operation="renew",
                            use_balance=True,
                            allow_early_downgrade=has_due_downgrade,
                            idempotency_key=idem_key,
                            promo_ref_time=current_time,
                        )
                        if res.get("status") == "paid":
                            _autorenew_retry_state.pop(std_retry_key, None)
                            if not res.get("idempotent") and not user.is_bot_blocked:
                                await session.refresh(vless_sub)
                                push_tg_id = user.telegram_id
                                charged_val = int(res.get("charged_balance", due_rub))
                                push_text = NOTIFY_STANDARD_AUTORENEWED.format(
                                    amount=charged_val,
                                    devices=std_limit,
                                    date=format_datetime_msk(vless_sub.expires_at, "%d.%m.%Y %H:%M МСК") if vless_sub.expires_at else "—",
                                )
                                push_blocks = build_autorenewed_rich_blocks(
                                    service_name="Стандарт",
                                    devices=std_limit,
                                    amount_rub=charged_val,
                                    expires_at=vless_sub.expires_at,
                                )
            except Exception as exc:
                if std_retry_key is not None:
                    attempts = _record_autorenew_failure(std_retry_key)
                    logger.warning(
                        "Standard auto-renew failed for user_id=%s (attempt %d/%d): %s",
                        uid,
                        attempts,
                        _AUTORENEW_MAX_ATTEMPTS,
                        exc,
                    )
                else:
                    logger.warning("Standard auto-renew failed for user_id=%s: %s", uid, exc)
                continue

            if push_tg_id and push_text:
                await _send_autorenew_notice(bot, push_tg_id, push_text, reply_markup=push_kb, rich_blocks=push_blocks)

        if len(std_ids) < 200:
            break


async def _send_pre_expiry_notifications(
    bot: Bot,
    current_time,
):
    async with session_scope() as session:
        stmt = (
            select(User.id)
            .join(VlessSubscription, VlessSubscription.user_id == User.id)
            .where(
                VlessSubscription.expires_at > current_time,
                VlessSubscription.expires_at <= current_time + timedelta(days=3),
                User.is_bot_blocked.is_(False),
                User.is_deleted.is_(False),
                or_(
                    VlessSubscription.notified_3d.is_(False),
                    VlessSubscription.notified_1d.is_(False),
                    VlessSubscription.notified_2h.is_(False),
                ),
            )
            .order_by(VlessSubscription.expires_at.asc())
            .limit(500)
        )

        result = await session.execute(stmt)

        user_ids = [row[0] for row in result.all()]

    if not user_ids:
        return

    for i in range(0, len(user_ids), NOTIFICATION_BATCH_SIZE):
        batch_ids = user_ids[i : i + NOTIFICATION_BATCH_SIZE]

        for uid in batch_ids:
            telegram_id: int | None = None
            msg: str | None = None
            rich_blocks: list[Any] | None = None
            reply_kb: InlineKeyboardMarkup | None = None
            notification_type: str | None = None
            retry_count = 0

            async with session_scope() as session:
                user = await session.scalar(
                    select(User).where(User.id == uid).with_for_update(skip_locked=True)
                )
                if user is None:
                    continue

                vless_sub = await session.scalar(
                    select(VlessSubscription).where(VlessSubscription.user_id == uid).with_for_update(skip_locked=True)
                )
                if vless_sub is None:
                    continue

                if user.is_bot_blocked or user.is_deleted:
                    continue

                if not vless_sub.expires_at or vless_sub.expires_at <= current_time:
                    continue

                if vless_sub.expires_at > current_time + timedelta(days=3):
                    continue

                retry_count = user.notification_retry_count or 0

                if retry_count >= MAX_RETRY_COUNT:
                    # Не помечаем notified_* как True при исчерпании ретраев, чтобы не терять уведомления при сбое Telegram.
                    user.notification_retry_count = 0
                    user.last_notification_attempt = None
                    await session.flush()

                    logger.warning(
                        "Max retries reached for user %s, will retry in next global cycle",
                        user.telegram_id,
                    )
                    continue

                if retry_count > 0 and user.last_notification_attempt:
                    backoff_delay = _get_backoff_delay(retry_count - 1)

                    time_since_last = (
                        current_time - user.last_notification_attempt
                    ).total_seconds()

                    if time_since_last < backoff_delay:
                        continue

                time_left = vless_sub.expires_at - current_time
                countdown_str = _format_countdown(time_left)
                date_str = format_datetime_msk(vless_sub.expires_at, "%d.%m.%Y %H:%M МСК")
                remaining_title: str | None = None

                if time_left <= timedelta(hours=2) and not vless_sub.notified_2h:
                    msg = NOTIFY_2H.format(date=date_str, countdown=countdown_str)
                    remaining_title = "осталось менее 2 часов"
                    notification_type = "2h"

                elif time_left <= timedelta(days=1) and not vless_sub.notified_1d:
                    msg = NOTIFY_1D.format(date=date_str, countdown=countdown_str)
                    remaining_title = "осталось менее суток"
                    notification_type = "1d"

                elif time_left <= timedelta(days=3) and not vless_sub.notified_3d:
                    msg = NOTIFY_3D.format(date=date_str, countdown=countdown_str)
                    remaining_title = "осталось менее 3 дней"
                    notification_type = "3d"

                if not msg or not notification_type or not remaining_title:
                    continue

                if not is_permanent_subscription(vless_sub.expires_at):
                    addon_html, reply_kb, ar_meta = await _build_pre_expiry_autorenew_addon(
                        session,
                        user,
                        service="standard",
                        auto_renew_enabled=bool(vless_sub.auto_renew_enabled),
                        vless_sub=vless_sub,
                    )
                    msg = f"{msg}{addon_html}"
                    rich_blocks = build_pre_expiry_rich_blocks(
                        service_name="Стандарт",
                        remaining_title=remaining_title,
                        expires_at=vless_sub.expires_at,
                        countdown=countdown_str,
                        **ar_meta,
                    )
                else:
                    reply_kb = get_pre_expiry_keyboard()
                    rich_blocks = build_pre_expiry_rich_blocks(
                        service_name="Стандарт",
                        remaining_title=remaining_title,
                        expires_at=vless_sub.expires_at,
                        countdown=countdown_str,
                        autorenew_label="Не требуется",
                        cta_text="Продлить доступ",
                    )

                _maybe_reset_retry_on_type_change(
                    user,
                    notification_type,
                    vless_sub=vless_sub,
                )
                await session.flush()

                retry_count = user.notification_retry_count or 0
                telegram_id = user.telegram_id

            if telegram_id is None or msg is None or notification_type is None:
                continue

            send_ok = False
            send_err: Exception | None = None
            try:
                await transactional_send_limiter.acquire()
                await send_rich_or_html(
                    bot,
                    telegram_id,
                    banner_name=None,
                    blocks=rich_blocks or [],
                    fallback_html=msg,
                    fallback_markup=reply_kb or get_pre_expiry_keyboard(),
                    raise_forbidden=True,
                )
                send_ok = True
            except Exception as e:
                send_err = e

            async with session_scope() as session:
                user = await session.scalar(
                    select(User).where(User.id == uid).with_for_update()
                )
                if user is None:
                    continue
                if send_ok:
                    vless_sub = await session.scalar(
                        select(VlessSubscription).where(VlessSubscription.user_id == uid).with_for_update()
                    )
                    user.notification_retry_count = 0
                    user.last_notification_attempt = current_time
                    if vless_sub is not None:
                        if notification_type == "2h":
                            vless_sub.notified_2h = True
                            vless_sub.notified_1d = True
                            vless_sub.notified_3d = True
                        elif notification_type == "1d":
                            vless_sub.notified_1d = True
                            vless_sub.notified_3d = True
                        elif notification_type == "3d":
                            vless_sub.notified_3d = True
                    await session.flush()
                elif send_err is not None:
                    if is_terminal_telegram_error(send_err):
                        logger.info("Marking user %s as blocked (terminal telegram error: %s)", telegram_id, send_err)
                        user.is_bot_blocked = True
                        await session.flush()
                    else:
                        user.notification_retry_count = retry_count + 1
                        user.last_notification_attempt = current_time
                        await session.flush()
                        logger.warning(
                            "Failed to send pre-expiry notification to %s: %s",
                            telegram_id,
                            send_err,
                        )


async def _send_post_expiry_notifications(
    bot: Bot,
    current_time,
):
    expiry_lookback = current_time - timedelta(days=14)

    async with session_scope() as session:
        stmt = (
            select(User.id)
            .join(VlessSubscription, VlessSubscription.user_id == User.id)
            .where(
                VlessSubscription.expires_at.is_not(None),
                VlessSubscription.expires_at < current_time,
                VlessSubscription.expires_at > expiry_lookback,
                User.is_bot_blocked.is_(False),
                User.is_deleted.is_(False),
                VlessSubscription.notified_expired.is_(False),
            )
            .order_by(VlessSubscription.expires_at.asc())
            .limit(500)
        )

        result = await session.execute(stmt)

        user_ids = [row[0] for row in result.all()]

    if not user_ids:
        return

    for i in range(0, len(user_ids), NOTIFICATION_BATCH_SIZE):
        batch_ids = user_ids[i : i + NOTIFICATION_BATCH_SIZE]

        for uid in batch_ids:
            telegram_id: int | None = None
            retry_count = 0

            async with session_scope() as session:
                user = await session.scalar(
                    select(User).where(User.id == uid).with_for_update(skip_locked=True)
                )
                if user is None:
                    continue

                vless_sub = await session.scalar(
                    select(VlessSubscription).where(VlessSubscription.user_id == uid).with_for_update(skip_locked=True)
                )
                if vless_sub is None or not vless_sub.expires_at or vless_sub.expires_at >= current_time:
                    continue

                if user.is_bot_blocked or user.is_deleted or vless_sub.notified_expired:
                    continue

                retry_count = user.notification_retry_count or 0

                if retry_count >= MAX_RETRY_COUNT:
                    user.notification_retry_count = 0
                    user.last_notification_attempt = None
                    await session.flush()

                    logger.warning(
                        "Max retries reached for user %s, will retry in next global cycle",
                        user.telegram_id,
                    )
                    continue

                if retry_count > 0 and user.last_notification_attempt:
                    backoff_delay = _get_backoff_delay(retry_count - 1)

                    time_since_last = (
                        current_time - user.last_notification_attempt
                    ).total_seconds()

                    if time_since_last < backoff_delay:
                        continue

                _maybe_reset_retry_on_type_change(
                    user,
                    "expired",
                    vless_sub=vless_sub,
                )
                await session.flush()

                retry_count = user.notification_retry_count or 0
                telegram_id = user.telegram_id

            if telegram_id is None:
                continue

            send_ok = False
            send_err: Exception | None = None
            try:
                await transactional_send_limiter.acquire()
                await send_rich_or_html(
                    bot,
                    telegram_id,
                    banner_name=None,
                    blocks=build_expired_rich_blocks(service_name="Стандарт"),
                    fallback_html=NOTIFY_EXPIRED,
                    fallback_markup=get_post_expiry_keyboard(),
                    raise_forbidden=True,
                )
                send_ok = True
            except Exception as e:
                send_err = e

            async with session_scope() as session:
                user = await session.scalar(
                    select(User).where(User.id == uid).with_for_update()
                )
                if user is None:
                    continue
                if send_ok:
                    vless_sub = await session.scalar(
                        select(VlessSubscription).where(VlessSubscription.user_id == uid).with_for_update()
                    )
                    user.notification_retry_count = 0
                    user.last_notification_attempt = current_time
                    if vless_sub is not None:
                        vless_sub.notified_expired = True
                    await session.flush()
                elif send_err is not None:
                    if is_terminal_telegram_error(send_err):
                        logger.info("Marking user %s as blocked (terminal telegram error: %s)", telegram_id, send_err)
                        user.is_bot_blocked = True
                        await session.flush()
                    else:
                        user.notification_retry_count = retry_count + 1
                        user.last_notification_attempt = current_time
                        await session.flush()
                        logger.warning(
                            "Failed to send post-expiry notification to %s: %s",
                            telegram_id,
                            send_err,
                        )


async def _send_white_internet_notifications(
    bot: Bot | None,
    current_time: datetime,
) -> None:
    if bot is None:
        return

    from config.enums import WhiteInternetStatus
    from database.models import User, WhiteInternetSubscription
    from bot.texts.runtime.notifications import (
        NOTIFY_WI_1D,
        NOTIFY_WI_2H,
        NOTIFY_WI_3D,
        NOTIFY_WI_EXPIRED,
    )

    expired_cutoff = current_time - timedelta(days=14)
    cutoff = current_time + timedelta(days=3)

    async with session_scope() as session:
        # Sweep stale subscriptions older than expired_cutoff so they exit ix_wi_subs_expiring_notify
        await session.execute(
            update(WhiteInternetSubscription)
            .where(
                WhiteInternetSubscription.status.in_([
                    WhiteInternetStatus.ACTIVE,
                    WhiteInternetStatus.EXHAUSTED,
                    WhiteInternetStatus.EXPIRED,
                ]),
                WhiteInternetSubscription.expires_at.is_not(None),
                WhiteInternetSubscription.expires_at < expired_cutoff,
                or_(
                    WhiteInternetSubscription.notified_3d.is_(False),
                    WhiteInternetSubscription.notified_1d.is_(False),
                    WhiteInternetSubscription.notified_2h.is_(False),
                    WhiteInternetSubscription.notified_expired.is_(False),
                ),
            )
            .values(
                notified_3d=True,
                notified_1d=True,
                notified_2h=True,
                notified_expired=True,
            )
        )

        stmt = (
            select(WhiteInternetSubscription.id)
            .join(User, WhiteInternetSubscription.user_id == User.id)
            .where(
                WhiteInternetSubscription.status.in_([
                    WhiteInternetStatus.ACTIVE,
                    WhiteInternetStatus.EXHAUSTED,
                    WhiteInternetStatus.EXPIRED,
                ]),
                WhiteInternetSubscription.expires_at.is_not(None),
                WhiteInternetSubscription.expires_at >= expired_cutoff,
                WhiteInternetSubscription.expires_at <= cutoff,
                or_(
                    WhiteInternetSubscription.notified_3d.is_(False),
                    WhiteInternetSubscription.notified_1d.is_(False),
                    WhiteInternetSubscription.notified_2h.is_(False),
                    WhiteInternetSubscription.notified_expired.is_(False),
                ),
                User.is_bot_blocked.is_(False),
                User.is_deleted.is_(False),
            )
            .order_by(WhiteInternetSubscription.expires_at.asc())
            .limit(500)
        )
        result = await session.execute(stmt)
        sub_ids = [row[0] for row in result.all()]

    if not sub_ids:
        return

    for i in range(0, len(sub_ids), NOTIFICATION_BATCH_SIZE):
        batch_ids = sub_ids[i : i + NOTIFICATION_BATCH_SIZE]
        for sid in batch_ids:
            target_user_id: int | None = None
            telegram_id: int | None = None
            notify_type: str | None = None
            msg: str | None = None
            wi_rich_blocks: list[Any] | None = None
            wi_reply_kb: InlineKeyboardMarkup | None = None

            async with session_scope() as session:
                sub = await session.scalar(
                    select(WhiteInternetSubscription)
                    .where(WhiteInternetSubscription.id == sid)
                    .with_for_update(skip_locked=True)
                )
                if sub is None:
                    continue

                if sub.status not in (
                    WhiteInternetStatus.ACTIVE,
                    WhiteInternetStatus.EXHAUSTED,
                    WhiteInternetStatus.EXPIRED,
                ):
                    continue

                if not sub.expires_at or sub.expires_at > cutoff or sub.expires_at < expired_cutoff:
                    continue

                user = await session.scalar(
                    select(User).where(User.id == sub.user_id)
                )
                if (
                    not user
                    or user.is_bot_blocked
                    or user.is_deleted
                ):
                    continue

                time_left = sub.expires_at - current_time
                wi_countdown = _format_countdown(time_left)
                wi_date_str = format_datetime_msk(sub.expires_at, "%d.%m.%Y %H:%M МСК")
                wi_remaining_title: str | None = None

                if time_left.total_seconds() <= 0:
                    if not sub.notified_expired:
                        notify_type = "expired"
                        msg = NOTIFY_WI_EXPIRED
                        wi_rich_blocks = build_expired_rich_blocks(service_name="Белый интернет")
                elif time_left <= timedelta(hours=2):
                    if not sub.notified_2h:
                        notify_type = "2h"
                        wi_remaining_title = "осталось менее 2 часов"
                        msg = NOTIFY_WI_2H.format(date=wi_date_str, countdown=wi_countdown)
                elif time_left <= timedelta(days=1):
                    if not sub.notified_1d:
                        notify_type = "1d"
                        wi_remaining_title = "осталось менее суток"
                        msg = NOTIFY_WI_1D.format(date=wi_date_str, countdown=wi_countdown)
                elif time_left <= timedelta(days=3) and not sub.notified_3d:
                    notify_type = "3d"
                    wi_remaining_title = "осталось менее 3 дней"
                    msg = NOTIFY_WI_3D.format(date=wi_date_str, countdown=wi_countdown)

                if not notify_type or not msg:
                    if time_left.total_seconds() <= 0:
                        logger.warning(
                            "WI sub %s expired without notify_type "
                            "(status=%s, flags 3d=%s 1d=%s 2h=%s expired=%s); "
                            "marking notified to avoid rescan loop",
                            sub.id,
                            sub.status,
                            sub.notified_3d,
                            sub.notified_1d,
                            sub.notified_2h,
                            sub.notified_expired,
                        )
                        sub.notified_expired = True
                        sub.notified_2h = True
                        sub.notified_1d = True
                        sub.notified_3d = True
                        await session.flush()
                    continue

                if notify_type != "expired":
                    addon_html, wi_reply_kb, wi_ar_meta = await _build_pre_expiry_autorenew_addon(
                        session,
                        user,
                        service="white_internet",
                        auto_renew_enabled=bool(sub.auto_renew_enabled),
                        wi_sub=sub,
                    )
                    msg = f"{msg}{addon_html}"
                    wi_rich_blocks = build_pre_expiry_rich_blocks(
                        service_name="Белый интернет",
                        remaining_title=wi_remaining_title or "",
                        expires_at=sub.expires_at,
                        countdown=wi_countdown,
                        **wi_ar_meta,
                    )

                target_user_id = user.id
                telegram_id = user.telegram_id

            if target_user_id is None or telegram_id is None or notify_type is None or msg is None:
                continue

            send_ok = False
            send_err: Exception | None = None
            try:
                await transactional_send_limiter.acquire()
                wi_kb = (
                    get_post_expiry_keyboard()
                    if notify_type == "expired"
                    else (wi_reply_kb or get_pre_expiry_keyboard())
                )
                await send_rich_or_html(
                    bot,
                    telegram_id,
                    banner_name=None,
                    blocks=wi_rich_blocks or [],
                    fallback_html=msg,
                    fallback_markup=wi_kb,
                    raise_forbidden=True,
                )
                send_ok = True
            except Exception as e:
                send_err = e

            if send_ok:
                async with session_scope() as session:
                    sub = await session.scalar(
                        select(WhiteInternetSubscription)
                        .where(WhiteInternetSubscription.id == sid)
                        .with_for_update()
                    )
                    if sub is not None:
                        if notify_type == "expired":
                            sub.notified_expired = True
                            sub.notified_2h = True
                            sub.notified_1d = True
                            sub.notified_3d = True
                        elif notify_type == "2h":
                            sub.notified_2h = True
                            sub.notified_1d = True
                            sub.notified_3d = True
                        elif notify_type == "1d":
                            sub.notified_1d = True
                            sub.notified_3d = True
                        elif notify_type == "3d":
                            sub.notified_3d = True
                        await session.flush()
            elif send_err is not None:
                if is_terminal_telegram_error(send_err):
                    logger.info("Marking user %s as blocked (terminal telegram error: %s)", telegram_id, send_err)
                    async with session_scope() as session:
                        user = await session.scalar(
                            select(User).where(User.id == target_user_id).with_for_update()
                        )
                        if user is not None:
                            user.is_bot_blocked = True
                            await session.flush()
                else:
                    logger.warning(
                        "Failed to send WI notification to %s: %s",
                        telegram_id,
                        send_err,
                    )
