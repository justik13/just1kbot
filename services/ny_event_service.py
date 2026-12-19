"""Domain service for the New Year 2026 seasonal event, bonus gift box, and friend guest pass."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import json
import logging
import re
import secrets
from typing import Any

from cachetools import TTLCache
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import (
    NY_EVENT_END_AT,
    NY_EVENT_END_LABEL,
    NY_EVENT_FRIEND_PASS_CLAIM_TTL_DAYS,
    NY_EVENT_FRIEND_PASS_DAYS,
    NY_EVENT_FRIEND_PASS_DEVICES,
    NY_EVENT_GIFT_PREFIX,
    NY_EVENT_KEY,
    NY_EVENT_LAUNCH_COUNT_KEY,
    NY_EVENT_LAUNCH_NOTIFIED_KEY,
    NY_EVENT_LAUNCH_PUSH_AT,
    NY_EVENT_MSK_TZ,
    NY_EVENT_PRIZE_TABLE,
    NY_EVENT_SCHEDULE_LABEL,
    NY_EVENT_SETTING_KEY,
    NY_EVENT_START_AT,
    NY_EVENT_YEAR,
    NY_WINTER_THEME_SETTING_KEY,
    REFERRAL_ACTIVE_MIN_TOPUP_RUB,
    STANDARD_PLANS,
    WHITE_INTERNET_BASE_PRICE_RUB,
    WHITE_INTERNET_TOPUP_PACKS,
)
from config.enums import AdminAuditAction, OrderStatus
from database.models import (
    AccountLedgerEntry,
    AuditLog,
    NyEventClaim,
    Order,
    SystemSetting,
    User,
    UserDevice,
    VlessSubscription,
    WhiteInternetSubscription,
)
from database.repositories.account_ledger_repo import (
    create_admin_adjustment,
    get_account_balance,
    get_account_balances_batch,
    lock_account_user,
)
from database.repositories.system_settings_repo import (
    get_system_setting,
    set_system_setting,
)
from database.repositories.users_repo import get_user_active_referrals_count
from services.subscription import SubscriptionService
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)

_NY_EVENT_LAUNCH_LOCK_KEY = 20261209
NY_EVENT_LAUNCH_CURSOR_KEY = "ny2026_launch_last_user_id"
NY_EVENT_LAUNCH_RETRY_KEY = "ny2026_launch_retry_user_ids"
_NY_EVENT_LAUNCH_IN_PROCESS_LOCK = asyncio.Lock()
_NY_EVENT_LAUNCH_MAX_RETRY_ATTEMPTS = 5
_NY_EVENT_LAUNCH_MAX_OUTAGE_ROLLBACKS = 24
_NY_EVENT_LAUNCH_RETRY_ATTEMPTS: dict[int, int] = {}
_ny_event_launch_outage_streak: int = 0

_GIFT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,24}$")
_CLUB_STATS_CACHE: TTLCache[str, tuple[float, float, float, int]] = TTLCache(
    maxsize=4, ttl=300
)


def _format_msk_date(dt: datetime) -> str:
    localized = dt.astimezone(NY_EVENT_MSK_TZ) if dt.tzinfo is not None else dt
    return localized.strftime("%d.%m.%Y")


@dataclass(frozen=True)
class FriendGiftClaimResult:
    status: str  # "claimed" | "event_disabled" | "not_found" | "already_claimed" | "already_claimed_by_self" | "self_claim" | "not_eligible"
    days: int = NY_EVENT_FRIEND_PASS_DAYS
    device_limit: int = NY_EVENT_FRIEND_PASS_DEVICES
    referrer_attached: bool = False
    sender_telegram_id: int | None = None


def parse_ny_gift_token(command_args: str) -> str | None:
    """Extract raw gift token from '/start nygift_<token>' arguments."""
    raw = (command_args or "").strip()
    if not raw.startswith(NY_EVENT_GIFT_PREFIX):
        return None
    token = raw[len(NY_EVENT_GIFT_PREFIX):].strip()
    if not _GIFT_TOKEN_RE.match(token):
        return None
    return token


def _prize_note_for_amount(rub: int) -> str:
    std_7d = int(STANDARD_PLANS.get(7, (39, 12))[0])
    std_30d = int(STANDARD_PLANS.get(30, (99, 30))[0])
    wi_30d = int(WHITE_INTERNET_BASE_PRICE_RUB)
    wi_10gb = int(WHITE_INTERNET_TOPUP_PACKS.get(10, Decimal("40")))
    wi_25gb = int(WHITE_INTERNET_TOPUP_PACKS.get(25, Decimal("100")))

    if rub >= wi_30d:
        return "Целый месяц «Белого интернета» за счёт бонусов"
    if rub >= std_30d:
        return f"Полный месяц «Стандарта» ({std_30d} ₽) или +{25} ГБ БИ ({wi_25gb} ₽)"
    if rub >= int(std_30d * 0.7):
        rem = max(0, std_30d - rub)
        return f"Покрывает большую часть месяца «Стандарта» (доплата {rem} ₽)"
    if rub >= std_7d:
        return f"Хватает на 7 дн. «Стандарта» ({std_7d} ₽) или +10 ГБ БИ ({wi_10gb} ₽)"
    rem = max(0, std_30d - rub)
    return f"Доплата за месяц «Стандарта» снизится до {rem} ₽"


def serialize_prize_table() -> list[dict[str, Any]]:
    return [
        {
            "rub": rub,
            "tier": tier,
            "label": label,
            "note": _prize_note_for_amount(rub),
        }
        for rub, _weight, tier, label in NY_EVENT_PRIZE_TABLE
    ]


def _prize_meta(rub: int) -> dict[str, Any]:
    for amount, _weight, tier, label in NY_EVENT_PRIZE_TABLE:
        if amount == rub:
            return {
                "rub": amount,
                "tier": tier,
                "label": label,
                "note": _prize_note_for_amount(amount),
            }
    return {
        "rub": rub,
        "tier": "ice",
        "label": "Бонус",
        "note": _prize_note_for_amount(rub),
    }


def _draw_weighted_prize() -> int:
    total_weight = sum(weight for _, weight, _, _ in NY_EVENT_PRIZE_TABLE)
    pick = secrets.randbelow(total_weight)
    cursor = 0
    for rub, weight, _, _ in NY_EVENT_PRIZE_TABLE:
        cursor += weight
        if pick < cursor:
            return rub
    return NY_EVENT_PRIZE_TABLE[0][0]


def _is_setting_allowed(raw: str | None) -> bool:
    val = str(raw or "").strip().lower()
    return val not in ("false", "0", "no", "off", "force_off")


def is_within_ny_event_schedule(now: datetime | None = None) -> bool:
    ref_now = now or now_utc()
    return NY_EVENT_START_AT <= ref_now < NY_EVENT_END_AT


async def is_ny_event_allowed(session: AsyncSession) -> bool:
    raw = await get_system_setting(session, NY_EVENT_SETTING_KEY, "true")
    return _is_setting_allowed(raw)


async def is_ny_winter_theme_allowed(session: AsyncSession) -> bool:
    raw = await get_system_setting(session, NY_WINTER_THEME_SETTING_KEY, "true")
    return _is_setting_allowed(raw)


async def is_ny_winter_theme_enabled(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> bool:
    """Winter visual theme starts on Dec 9 MSK and stays on until manually disabled."""
    ref_now = now or now_utc()
    if ref_now < NY_EVENT_START_AT:
        return False
    return await is_ny_winter_theme_allowed(session)


async def is_ny_event_enabled(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> bool:
    if not is_within_ny_event_schedule(now):
        return False
    return await is_ny_event_allowed(session)


def user_has_year_recap(user: User, *, qualified: bool) -> bool:
    """Users registered before Dec 9 with >= 67 RUB paid get full 2026 Wrapped."""
    return bool(
        qualified
        and user.created_at is not None
        and user.created_at < NY_EVENT_START_AT
    )


def _real_money_order_filter():
    return (
        Order.status == OrderStatus.PAID,
        or_(
            Order.service_type == "topup",
            Order.payment_method != "wallet",
        ),
    )


async def _get_real_paid_total_rub(session: AsyncSession, user_id: int) -> Decimal:
    total = await session.scalar(
        select(func.coalesce(func.sum(Order.amount_rub), 0)).where(
            Order.user_id == user_id,
            *_real_money_order_filter(),
        )
    )
    return Decimal(str(total or 0))


async def _is_user_qualified(session: AsyncSession, user: User, *, debt_rub: Decimal) -> bool:
    if user.is_deleted or user.financial_hold or debt_rub > 0:
        return False
    paid_total = await _get_real_paid_total_rub(session, user.id)
    return paid_total >= Decimal(str(REFERRAL_ACTIVE_MIN_TOPUP_RUB))


async def _get_or_create_claim(
    session: AsyncSession,
    user_id: int,
    *,
    for_update: bool = False,
) -> NyEventClaim:
    stmt = select(NyEventClaim).where(
        NyEventClaim.user_id == user_id,
        NyEventClaim.event_key == NY_EVENT_KEY,
    )
    if for_update:
        stmt = stmt.with_for_update()
    claim = await session.scalar(stmt)
    if claim is None:
        claim = NyEventClaim(user_id=user_id, event_key=NY_EVENT_KEY)
        session.add(claim)
        await session.flush()
    return claim


def _resolve_user_title(days_with_us: int, paid_orders: int, active_friends: int) -> str:
    if active_friends >= 2:
        return "Амбассадор клуба"
    if days_with_us >= 150 or paid_orders >= 4:
        return "Давний участник"
    if paid_orders >= 2:
        return "Постоянный участник"
    return "Участник клуба"


def _build_gift_link(bot_username: str, token: str | None) -> str | None:
    if not token:
        return None
    clean_bot = (bot_username or "").strip().lstrip("@")
    if not clean_bot:
        return None
    return f"https://t.me/{clean_bot}?start={NY_EVENT_GIFT_PREFIX}{token}"


def _is_gift_claimed(claim: NyEventClaim | None) -> bool:
    return bool(
        claim is not None
        and (claim.gift_claimed_at is not None or claim.gift_claimed_by_user_id is not None)
    )


async def _build_post_event_payload(
    session: AsyncSession,
    user: User,
    *,
    bot_username: str,
    theme_enabled: bool,
    ref_now: datetime,
) -> dict[str, Any]:
    """Return payload after NY event ends while keeping unclaimed gift links valid during TTL."""
    payload: dict[str, Any] = {
        "enabled": False,
        "theme_enabled": theme_enabled,
    }
    ttl_horizon = NY_EVENT_END_AT + timedelta(days=NY_EVENT_FRIEND_PASS_CLAIM_TTL_DAYS)
    if ref_now <= ttl_horizon and await is_ny_event_allowed(session):
        claim = await session.scalar(
            select(NyEventClaim).where(
                NyEventClaim.user_id == user.id,
                NyEventClaim.event_key == NY_EVENT_KEY,
            )
        )
        if (
            claim is not None
            and claim.gift_token
            and not _is_gift_claimed(claim)
            and claim.gift_created_at is not None
        ):
            expires_at = claim.gift_created_at + timedelta(days=NY_EVENT_FRIEND_PASS_CLAIM_TTL_DAYS)
            if ref_now <= expires_at:
                gift_link = _build_gift_link(bot_username, claim.gift_token)
                if gift_link:
                    payload.update({
                        "event_year": NY_EVENT_YEAR,
                        "friend_pass_days": NY_EVENT_FRIEND_PASS_DAYS,
                        "gift_token": claim.gift_token,
                        "gift_link": gift_link,
                        "gift_claimed": False,
                        "gift_expires_at": expires_at.isoformat(),
                    })
    return payload


async def _get_club_recap_stats(session: AsyncSession) -> tuple[float, float, float, int]:
    """Load and cache aggregate club traffic/device counts for zero-usage users."""
    cached_club = _CLUB_STATS_CACHE.get(NY_EVENT_KEY)
    if cached_club is not None:
        return cached_club

    club_row = (
        await session.execute(
            select(
                func.coalesce(func.sum(func.coalesce(User.total_traffic_bytes, 0)), 0),
                func.coalesce(func.sum(func.coalesce(User.total_wi_traffic_bytes, 0)), 0),
            ).where(User.is_deleted.is_(False))
        )
    ).one()
    club_std_bytes = max(0, int(club_row[0] or 0))
    club_wi_bytes = max(0, int(club_row[1] or 0))
    club_total_bytes = club_std_bytes + club_wi_bytes
    club_std_gb = round(club_std_bytes / (1024 ** 3), 1)
    club_wi_gb = round(club_wi_bytes / (1024 ** 3), 1)
    club_traffic_gb = round(club_total_bytes / (1024 ** 3), 1)
    club_devices_count = int(
        await session.scalar(
            select(func.count(UserDevice.id))
            .join(User, User.id == UserDevice.user_id)
            .where(User.is_deleted.is_(False))
        )
        or 0
    )
    result = (club_traffic_gb, club_std_gb, club_wi_gb, club_devices_count)
    _CLUB_STATS_CACHE[NY_EVENT_KEY] = result
    return result


async def _build_user_recap_stats(
    session: AsyncSession,
    user: User,
    order_row: Any,
    *,
    devices_count: int,
    active_friends: int | None,
    ref_now: datetime,
) -> dict[str, Any]:
    """Compute personal and club Year-in-Review stats for eligible NY2026 users."""
    created_at = user.created_at or ref_now
    days_with_us = max(1, (ref_now - created_at).days)
    joined_date = _format_msk_date(created_at)

    member_number = int(
        await session.scalar(
            select(func.count(User.id)).where(
                User.is_deleted.is_(False),
                or_(
                    User.created_at < created_at,
                    and_(User.created_at == created_at, User.id <= user.id),
                ),
            )
        )
        or 1
    )

    std_bytes = max(0, int(user.total_traffic_bytes or 0))
    wi_bytes = max(0, int(user.total_wi_traffic_bytes or 0))
    total_bytes = std_bytes + wi_bytes
    std_traffic_gb = round(std_bytes / (1024 ** 3), 1)
    wi_traffic_gb = round(wi_bytes / (1024 ** 3), 1)
    traffic_gb = round(total_bytes / (1024 ** 3), 1)
    std_share_pct = round((std_bytes / total_bytes) * 100) if total_bytes > 0 else 100

    tariff_orders = int(order_row[1] or 0)
    all_paid_orders = int(order_row[2] or 0)
    paid_orders = tariff_orders if tariff_orders > 0 else all_paid_orders
    paid_days = int(order_row[3] or 0)
    first_paid_dt = order_row[4]
    first_paid_date = _format_msk_date(first_paid_dt) if first_paid_dt else joined_date

    resolved_active_friends = (
        int(active_friends)
        if active_friends is not None
        else await get_user_active_referrals_count(session, user.telegram_id)
    )
    bonus_earned_rub = int(
        await session.scalar(
            select(func.coalesce(func.sum(AccountLedgerEntry.amount), 0)).where(
                AccountLedgerEntry.user_id == user.id,
                AccountLedgerEntry.bucket == "bonus",
                AccountLedgerEntry.amount > 0,
                or_(
                    AccountLedgerEntry.metadata_["source"].astext.is_(None),
                    AccountLedgerEntry.metadata_["source"].astext != "ny2026_box",
                ),
            )
        )
        or 0
    )

    club_traffic_gb = club_std_gb = club_wi_gb = 0.0
    club_devices_count = 0
    if total_bytes <= 0 and devices_count == 0:
        club_traffic_gb, club_std_gb, club_wi_gb, club_devices_count = await _get_club_recap_stats(session)

    return {
        "days_with_us": days_with_us,
        "joined_date": joined_date,
        "member_number": member_number,
        "paid_days": paid_days,
        "first_paid_date": first_paid_date,
        "traffic_bytes": total_bytes,
        "traffic_gb": traffic_gb,
        "std_traffic_gb": std_traffic_gb,
        "wi_traffic_gb": wi_traffic_gb,
        "std_share_pct": std_share_pct,
        "devices_count": devices_count,
        "paid_orders": paid_orders,
        "active_friends": resolved_active_friends,
        "bonus_earned_rub": bonus_earned_rub,
        "title": _resolve_user_title(days_with_us, paid_orders, resolved_active_friends),
        "club_traffic_gb": club_traffic_gb,
        "club_std_gb": club_std_gb,
        "club_wi_gb": club_wi_gb,
        "club_devices_count": club_devices_count,
    }


async def get_user_ny_event_state(
    session: AsyncSession,
    user: User,
    *,
    bot_username: str,
    debt_rub: Decimal,
    devices_count: int,
    active_friends: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build complete NY2026 event & winter theme state for the user dashboard."""
    ref_now = now or now_utc()
    if ref_now < NY_EVENT_START_AT or user.is_deleted or user.financial_hold:
        return {"enabled": False, "theme_enabled": False}

    theme_enabled = await is_ny_winter_theme_enabled(session, now=ref_now)
    event_enabled = await is_ny_event_enabled(session, now=ref_now)
    if not event_enabled:
        return await _build_post_event_payload(
            session,
            user,
            bot_username=bot_username,
            theme_enabled=theme_enabled,
            ref_now=ref_now,
        )

    min_paid_rub = int(REFERRAL_ACTIVE_MIN_TOPUP_RUB)
    real_money_cond = or_(
        Order.service_type == "topup",
        Order.payment_method != "wallet",
    )
    order_row = (
        await session.execute(
            select(
                func.coalesce(func.sum(Order.amount_rub).filter(real_money_cond), 0),
                func.count(Order.id).filter(Order.service_type != "topup"),
                func.count(Order.id),
                func.coalesce(func.sum(func.coalesce(Order.duration_days, 0)), 0),
                func.min(func.coalesce(Order.paid_at, Order.created_at)),
            ).where(
                Order.user_id == user.id,
                Order.status == OrderStatus.PAID,
            )
        )
    ).one()
    real_paid_total = Decimal(str(order_row[0] or 0))
    qualified = bool(
        debt_rub <= 0 and real_paid_total >= Decimal(str(REFERRAL_ACTIVE_MIN_TOPUP_RUB))
    )
    if debt_rub > 0 or (bool(getattr(user, "topup_blocked", False)) and not qualified):
        return {"enabled": False, "theme_enabled": theme_enabled}
    has_year_recap = user_has_year_recap(user, qualified=qualified)

    claim = await session.scalar(
        select(NyEventClaim).where(
            NyEventClaim.user_id == user.id,
            NyEventClaim.event_key == NY_EVENT_KEY,
        )
    )
    box_prize_rub = int(claim.box_prize_rub) if claim and claim.box_prize_rub else None
    gift_token = claim.gift_token if claim else None

    payload: dict[str, Any] = {
        "enabled": True,
        "theme_enabled": theme_enabled,
        "event_year": NY_EVENT_YEAR,
        "next_year": NY_EVENT_YEAR + 1,
        "end_label": NY_EVENT_END_LABEL,
        "qualified": qualified,
        "has_year_recap": has_year_recap,
        "min_paid_rub": min_paid_rub,
        "friend_pass_days": NY_EVENT_FRIEND_PASS_DAYS,
        "friend_pass_devices": NY_EVENT_FRIEND_PASS_DEVICES,
        "prize_table": serialize_prize_table(),
        "box_opened": box_prize_rub is not None,
        "box_prize": _prize_meta(box_prize_rub) if box_prize_rub is not None else None,
        "gift_token": gift_token,
        "gift_link": _build_gift_link(bot_username, gift_token),
        "gift_claimed": _is_gift_claimed(claim),
        "stats": None,
    }

    if not has_year_recap:
        return payload

    payload["stats"] = await _build_user_recap_stats(
        session,
        user,
        order_row,
        devices_count=devices_count,
        active_friends=active_friends,
        ref_now=ref_now,
    )
    return payload


async def mark_wrapped_viewed(session: AsyncSession, user: User) -> bool:
    """Record first click/open of NY2026 banner (both qualified and unpaid promo per 7A)."""
    if not await is_ny_event_enabled(session):
        return False
    if user.is_deleted or user.financial_hold:
        return False
    await lock_account_user(session, user.id)
    claim = await _get_or_create_claim(session, user.id, for_update=True)
    if claim.wrapped_viewed_at is None:
        claim.wrapped_viewed_at = now_utc()
        await session.flush()
    return True


async def open_ny_gift_box(session: AsyncSession, user: User) -> dict[str, Any]:
    """Atomically draw and credit the user's one-time NY2026 bonus gift box."""
    if not await is_ny_event_enabled(session):
        raise ValueError("Новогодний ивент сейчас не активен")

    locked_user = await lock_account_user(session, user.id)
    bal = await get_account_balance(session, user_id=locked_user.id, locked_user=locked_user)
    if bal.debt > 0:
        raise ValueError(
            "На счёте есть задолженность. Погасите долг, чтобы участвовать в новогодней акции."
        )
    if not await _is_user_qualified(session, locked_user, debt_rub=bal.debt):
        raise ValueError(
            f"Новогодняя коробка открывается после оплаты от {int(REFERRAL_ACTIVE_MIN_TOPUP_RUB)} ₽"
        )

    claim = await _get_or_create_claim(session, locked_user.id, for_update=True)
    if claim.box_prize_rub is not None:
        return {
            "already_opened": True,
            "prize": _prize_meta(int(claim.box_prize_rub)),
            "balance": {
                "real": int(bal.real_available),
                "bonus": int(bal.bonus_available),
                "total": int(bal.available),
                "debt": int(bal.debt),
            },
        }

    prize_rub = _draw_weighted_prize()
    now = now_utc()
    claim.box_prize_rub = prize_rub
    claim.box_opened_at = now
    if claim.wrapped_viewed_at is None:
        claim.wrapped_viewed_at = now
    await session.flush()

    await create_admin_adjustment(
        session,
        user_id=locked_user.id,
        signed_amount=prize_rub,
        idempotency_key=f"ny_event:{NY_EVENT_KEY}:box:{locked_user.id}",
        metadata={
            "source": "ny2026_box",
            "event_key": NY_EVENT_KEY,
            "description": f"Новогодний бонус {NY_EVENT_YEAR}",
        },
        locked_user=locked_user,
    )
    new_bal = await get_account_balance(
        session, user_id=locked_user.id, locked_user=locked_user
    )
    return {
        "already_opened": False,
        "prize": _prize_meta(prize_rub),
        "balance": {
            "real": int(new_bal.real_available),
            "bonus": int(new_bal.bonus_available),
            "total": int(new_bal.available),
            "debt": int(new_bal.debt),
        },
    }


async def create_friend_gift_pass(
    session: AsyncSession,
    user: User,
    *,
    bot_username: str,
) -> dict[str, Any]:
    """Create or return the user's single 7-day Standard guest pass for a new friend."""
    if not await is_ny_event_enabled(session):
        raise ValueError("Новогодний ивент сейчас не активен")

    locked_user = await lock_account_user(session, user.id)
    bal = await get_account_balance(session, user_id=locked_user.id, locked_user=locked_user)
    if bal.debt > 0:
        raise ValueError(
            "На счёте есть задолженность. Погасите долг, чтобы участвовать в новогодней акции."
        )
    if not await _is_user_qualified(session, locked_user, debt_rub=bal.debt):
        raise ValueError(
            f"Гостевой пропуск открывается после оплаты от {int(REFERRAL_ACTIVE_MIN_TOPUP_RUB)} ₽"
        )

    claim = await _get_or_create_claim(session, locked_user.id, for_update=True)
    created = False
    if not claim.gift_token:
        claim.gift_token = secrets.token_urlsafe(9)
        claim.gift_created_at = now_utc()
        await session.flush()
        created = True

    return {
        "created": created,
        "gift_token": claim.gift_token,
        "gift_link": _build_gift_link(bot_username, claim.gift_token),
        "gift_claimed": _is_gift_claimed(claim),
    }


async def _log_ny_gift_click(
    session: AsyncSession,
    *,
    recipient_user_id: int,
    token: str,
    status: str,
    sender_user_id: int | None = None,
) -> None:
    from services.audit_service import AuditService

    token_prefix = token[:6]
    existing_click = await session.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.action == AdminAuditAction.NY_GIFT_CLICK,
            AuditLog.target_type == "ny_event_gift",
            AuditLog.target_id == recipient_user_id,
            AuditLog.details["event_key"].astext == NY_EVENT_KEY,
            AuditLog.details["token_prefix"].astext == token_prefix,
            AuditLog.details["status"].astext == status,
        )
        .limit(1)
    )
    if existing_click is not None:
        return

    await AuditService.log_action(
        session,
        admin_id=0,
        action=AdminAuditAction.NY_GIFT_CLICK,
        target_type="ny_event_gift",
        target_id=recipient_user_id,
        details={
            "event_key": NY_EVENT_KEY,
            "status": status,
            "token_prefix": token_prefix,
            "sender_user_id": sender_user_id,
        },
    )


async def claim_friend_gift_pass(
    session: AsyncSession,
    token: str,
    recipient: User,
) -> FriendGiftClaimResult:
    """Atomically claim a 7-day Standard guest pass for a brand-new user via /start."""
    ref_now = now_utc()
    if ref_now < NY_EVENT_START_AT or not await is_ny_event_allowed(session):
        await _log_ny_gift_click(
            session, recipient_user_id=recipient.id, token=token, status="event_disabled"
        )
        return FriendGiftClaimResult(status="event_disabled")

    claim = await session.scalar(
        select(NyEventClaim)
        .where(
            NyEventClaim.event_key == NY_EVENT_KEY,
            NyEventClaim.gift_token == token,
        )
        .with_for_update()
    )
    if claim is None:
        return FriendGiftClaimResult(status="not_found")
    if claim.user_id == recipient.id:
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status="self_claim",
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status="self_claim")
    if _is_gift_claimed(claim):
        st = "already_claimed_by_self" if claim.gift_claimed_by_user_id == recipient.id else "already_claimed"
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status=st,
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status=st)

    within_ttl = bool(
        claim.gift_created_at is not None
        and ref_now
        <= claim.gift_created_at + timedelta(days=NY_EVENT_FRIEND_PASS_CLAIM_TTL_DAYS)
    )
    if not is_within_ny_event_schedule(ref_now) and not within_ttl:
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status="event_disabled",
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status="event_disabled")

    locked_recipient = await lock_account_user(session, recipient.id)
    if locked_recipient.financial_hold or locked_recipient.is_deleted:
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status="not_eligible",
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status="not_eligible")

    already_claimed_any = await session.scalar(
        select(NyEventClaim.id).where(
            NyEventClaim.event_key == NY_EVENT_KEY,
            NyEventClaim.gift_claimed_by_user_id == locked_recipient.id,
        )
    )
    if already_claimed_any is not None:
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status="not_eligible",
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status="not_eligible")

    paid_count = int(
        await session.scalar(
            select(func.count(Order.id)).where(
                Order.user_id == locked_recipient.id,
                or_(
                    Order.status.in_([
                        OrderStatus.PAID,
                        OrderStatus.REFUNDED,
                        OrderStatus.PARTIALLY_REFUNDED,
                    ]),
                    Order.paid_at.is_not(None),
                ),
            )
        )
        or 0
    )
    has_vless_history = await session.scalar(
        select(VlessSubscription.id).where(
            VlessSubscription.user_id == locked_recipient.id,
            VlessSubscription.expires_at.is_not(None),
        )
    )
    has_wi_history = await session.scalar(
        select(WhiteInternetSubscription.id).where(
            WhiteInternetSubscription.user_id == locked_recipient.id,
        )
    )
    if paid_count > 0 or has_vless_history is not None or has_wi_history is not None:
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status="not_eligible",
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status="not_eligible")

    sender = await session.get(User, claim.user_id)
    if sender is None or sender.is_deleted or sender.financial_hold:
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status="event_disabled",
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status="event_disabled")

    sender_bal = await get_account_balance(session, user_id=sender.id)
    if not await _is_user_qualified(session, sender, debt_rub=sender_bal.debt):
        await _log_ny_gift_click(
            session,
            recipient_user_id=recipient.id,
            token=token,
            status="event_disabled",
            sender_user_id=claim.user_id,
        )
        return FriendGiftClaimResult(status="event_disabled")

    from services.audit_service import AuditService

    referrer_attached = False
    if locked_recipient.referred_by is None:
        is_valid_ref = await SubscriptionService._validate_referral(
            session, locked_recipient.telegram_id, sender.telegram_id
        )
        if is_valid_ref:
            locked_recipient.referred_by = sender.telegram_id
            locked_recipient.is_newly_referred = True
            referrer_attached = True
            await AuditService.log_action(
                session,
                admin_id=0,
                action=AdminAuditAction.REFERRAL_ATTACHED,
                target_type="user",
                target_id=locked_recipient.id,
                details={
                    "referrer_telegram_id": sender.telegram_id,
                    "source": "ny2026_friend_pass",
                },
            )

    claim.gift_claimed_by_user_id = locked_recipient.id
    claim.gift_claimed_at = now_utc()
    await session.flush()

    await SubscriptionService.extend_subscription(
        session,
        locked_recipient.telegram_id,
        days=NY_EVENT_FRIEND_PASS_DAYS,
        new_device_limit=NY_EVENT_FRIEND_PASS_DEVICES,
        reason="ny2026_friend_pass",
    )
    await AuditService.log_action(
        session,
        admin_id=0,
        action=AdminAuditAction.GRANT,
        target_type="user",
        target_id=locked_recipient.id,
        details={
            "source": "ny2026_friend_pass",
            "sender_user_id": claim.user_id,
            "days": NY_EVENT_FRIEND_PASS_DAYS,
            "device_limit": NY_EVENT_FRIEND_PASS_DEVICES,
        },
    )
    await _log_ny_gift_click(
        session,
        recipient_user_id=locked_recipient.id,
        token=token,
        status="claimed",
        sender_user_id=claim.user_id,
    )
    return FriendGiftClaimResult(
        status="claimed",
        days=NY_EVENT_FRIEND_PASS_DAYS,
        device_limit=NY_EVENT_FRIEND_PASS_DEVICES,
        referrer_attached=referrer_attached,
        sender_telegram_id=sender.telegram_id if not sender.is_bot_blocked else None,
    )


def _qualified_user_ids_select():
    min_paid = Decimal(str(REFERRAL_ACTIVE_MIN_TOPUP_RUB))
    debt_subq = (
        select(AccountLedgerEntry.user_id)
        .where(AccountLedgerEntry.bucket == "real")
        .group_by(AccountLedgerEntry.user_id)
        .having(func.coalesce(func.sum(AccountLedgerEntry.amount), 0) < 0)
    )
    return (
        select(Order.user_id)
        .join(User, User.id == Order.user_id)
        .where(
            User.is_deleted.is_(False),
            User.financial_hold.is_(False),
            User.id.notin_(debt_subq),
            *_real_money_order_filter(),
        )
        .group_by(Order.user_id)
        .having(func.coalesce(func.sum(Order.amount_rub), 0) >= min_paid)
    )


async def get_admin_ny_event_stats(session: AsyncSession) -> dict[str, Any]:
    """Return live NY2026 counters, schedule status, winter theme state, and launch-push state."""
    ref_now = now_utc()
    allowed = await is_ny_event_allowed(session)
    enabled = allowed and is_within_ny_event_schedule(ref_now)
    theme_allowed = await is_ny_winter_theme_allowed(session)
    theme_enabled = theme_allowed and ref_now >= NY_EVENT_START_AT
    if not allowed:
        status_label = "Выключен"
    elif enabled:
        status_label = "Активен"
    elif ref_now < NY_EVENT_START_AT:
        status_label = "Ждёт 9 дек"
    else:
        status_label = "Завершён"
    if not theme_allowed:
        theme_status_label = "Выключена"
    elif theme_enabled:
        theme_status_label = "Активна"
    else:
        theme_status_label = "Ждёт 9 дек"

    qual_ids_stmt = _qualified_user_ids_select()
    qualified_total = int(
        await session.scalar(select(func.count()).select_from(qual_ids_stmt.subquery())) or 0
    )

    is_qual_claim = NyEventClaim.user_id.in_(qual_ids_stmt)
    row = (
        await session.execute(
            select(
                func.count(NyEventClaim.id).filter(
                    NyEventClaim.wrapped_viewed_at.is_not(None),
                    is_qual_claim,
                ),
                func.count(NyEventClaim.id).filter(
                    NyEventClaim.wrapped_viewed_at.is_not(None),
                    ~is_qual_claim,
                ),
                func.count(NyEventClaim.id).filter(NyEventClaim.box_opened_at.is_not(None)),
                func.coalesce(func.sum(NyEventClaim.box_prize_rub), 0),
                func.count(NyEventClaim.id).filter(NyEventClaim.gift_token.is_not(None)),
                func.count(NyEventClaim.id).filter(NyEventClaim.gift_claimed_at.is_not(None)),
            )
            .join(User, User.id == NyEventClaim.user_id)
            .where(
                NyEventClaim.event_key == NY_EVENT_KEY,
                User.is_deleted.is_(False),
            )
        )
    ).one()

    gift_clicks_total = int(
        await session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == AdminAuditAction.NY_GIFT_CLICK,
                AuditLog.target_type == "ny_event_gift",
            )
        )
        or 0
    )

    launch_rows = (
        await session.execute(
            select(SystemSetting.key, SystemSetting.value).where(
                SystemSetting.key.in_(
                    [NY_EVENT_LAUNCH_NOTIFIED_KEY, NY_EVENT_LAUNCH_COUNT_KEY]
                )
            )
        )
    ).all()
    launch_map = {str(k): v for k, v in launch_rows}
    launch_notified_at = launch_map.get(NY_EVENT_LAUNCH_NOTIFIED_KEY) or None
    try:
        launch_notified_count = int(launch_map.get(NY_EVENT_LAUNCH_COUNT_KEY) or 0)
    except (TypeError, ValueError):
        launch_notified_count = 0

    if launch_notified_at:
        launch_status_label = f"отправлена ({launch_notified_count} чел.)"
    elif not allowed:
        launch_status_label = "отключена (ивент выключен)"
    elif ref_now < NY_EVENT_LAUNCH_PUSH_AT:
        launch_status_label = "ждёт 9 дек 10:00 МСК"
    elif enabled:
        launch_status_label = "готова к отправке"
    else:
        launch_status_label = "не отправлялась (ивент завершён)"

    return {
        "allowed": allowed,
        "enabled": enabled,
        "status_label": status_label,
        "theme_allowed": theme_allowed,
        "theme_enabled": theme_enabled,
        "theme_status_label": theme_status_label,
        "schedule_label": NY_EVENT_SCHEDULE_LABEL,
        "end_label": NY_EVENT_END_LABEL,
        "event_year": NY_EVENT_YEAR,
        "min_paid_rub": int(REFERRAL_ACTIVE_MIN_TOPUP_RUB),
        "qualified_total": qualified_total,
        "views": int(row[0] or 0),
        "unpaid_views": int(row[1] or 0),
        "boxes_opened": int(row[2] or 0),
        "bonus_total_rub": int(row[3] or 0),
        "gifts_created": int(row[4] or 0),
        "gifts_claimed": int(row[5] or 0),
        "gift_clicks_total": gift_clicks_total,
        "launch_notified_at": launch_notified_at,
        "launch_notified_count": launch_notified_count,
        "launch_status_label": launch_status_label,
    }


def _user_brief(user: User | None) -> dict[str, Any] | None:
    if user is None:
        return None
    return {
        "id": int(user.id),
        "telegram_id": int(user.telegram_id),
        "username": user.username,
        "first_name": user.first_name,
    }


def _compute_ny_prize_breakdown(claims: list[NyEventClaim]) -> tuple[list[dict[str, Any]], float]:
    """Aggregate opened box counts by denomination and compute average prize."""
    prize_counts: dict[int, int] = {rub: 0 for rub, _w, _t, _l in NY_EVENT_PRIZE_TABLE}
    extra_prizes: dict[int, int] = {}
    opened_total_rub = 0
    opened_cnt = 0
    for c in claims:
        if c.box_prize_rub is not None:
            rub = int(c.box_prize_rub)
            opened_cnt += 1
            opened_total_rub += rub
            if rub in prize_counts:
                prize_counts[rub] += 1
            else:
                extra_prizes[rub] = extra_prizes.get(rub, 0) + 1
    breakdown = [
        {
            "rub": rub,
            "tier": tier,
            "label": label,
            "count": prize_counts[rub],
            "total_rub": rub * prize_counts[rub],
        }
        for rub, _w, tier, label in NY_EVENT_PRIZE_TABLE
    ]
    for rub, cnt in sorted(extra_prizes.items()):
        breakdown.append({
            "rub": rub,
            "tier": "ice",
            "label": "Бонус",
            "count": cnt,
            "total_rub": rub * cnt,
        })
    avg_prize_rub = round(opened_total_rub / opened_cnt, 1) if opened_cnt > 0 else 0.0
    return breakdown, avg_prize_rub


def _build_ny_participants_and_gifts(
    claims: list[NyEventClaim],
    claims_by_uid: dict[int, NyEventClaim],
    qual_ids: set[int],
    users_map: dict[int, User],
    paid_totals: dict[int, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[int], int, int]:
    """Assemble sorted participant rows and gift pass conversion list."""
    participant_uids = sorted(set(claims_by_uid.keys()) | qual_ids)
    participants: list[dict[str, Any]] = []
    for uid in participant_uids:
        u = users_map.get(uid)
        if u is None or u.is_deleted:
            continue
        c = claims_by_uid.get(uid)
        is_qual = uid in qual_ids
        if is_qual and u.created_at is not None and u.created_at < NY_EVENT_START_AT:
            cohort = "recap"
        elif is_qual:
            cohort = "box"
        else:
            cohort = "unpaid"
        claimed_by_user = (
            users_map.get(int(c.gift_claimed_by_user_id))
            if (c is not None and c.gift_claimed_by_user_id)
            else None
        )
        participants.append({
            "user": _user_brief(u),
            "cohort": cohort,
            "qualified": is_qual,
            "real_paid_rub": paid_totals.get(uid, 0),
            "wrapped_viewed_at": (
                c.wrapped_viewed_at.isoformat() if c and c.wrapped_viewed_at else None
            ),
            "box_prize_rub": int(c.box_prize_rub) if c and c.box_prize_rub is not None else None,
            "box_opened_at": c.box_opened_at.isoformat() if c and c.box_opened_at else None,
            "gift_created_at": c.gift_created_at.isoformat() if c and c.gift_created_at else None,
            "gift_claimed": _is_gift_claimed(c),
            "gift_claimed_at": c.gift_claimed_at.isoformat() if c and c.gift_claimed_at else None,
            "gift_claimed_by": _user_brief(claimed_by_user),
        })
    participants.sort(
        key=lambda p: (
            p["box_opened_at"]
            or p["gift_claimed_at"]
            or p["gift_created_at"]
            or p["wrapped_viewed_at"]
            or ""
        ),
        reverse=True,
    )

    claimed_recipient_ids: set[int] = set()
    gift_passes: list[dict[str, Any]] = []
    gifts_converted_paid_count = 0
    gifts_converted_paid_rub = 0
    min_active_rub = int(REFERRAL_ACTIVE_MIN_TOPUP_RUB)
    for c in claims:
        if not c.gift_token:
            continue
        sender_u = users_map.get(int(c.user_id))
        recip_u = (
            users_map.get(int(c.gift_claimed_by_user_id))
            if c.gift_claimed_by_user_id
            else None
        )
        recip_paid = paid_totals.get(int(recip_u.id), 0) if recip_u is not None else 0
        if recip_u is not None:
            claimed_recipient_ids.add(int(recip_u.id))
            if recip_paid > 0:
                gifts_converted_paid_count += 1
                gifts_converted_paid_rub += recip_paid
        referrer_attached = bool(
            sender_u is not None
            and recip_u is not None
            and recip_u.referred_by == sender_u.telegram_id
        )
        gift_passes.append({
            "sender": _user_brief(sender_u),
            "recipient": _user_brief(recip_u),
            "gift_created_at": c.gift_created_at.isoformat() if c.gift_created_at else None,
            "gift_claimed": _is_gift_claimed(c),
            "gift_claimed_at": c.gift_claimed_at.isoformat() if c.gift_claimed_at else None,
            "referrer_attached": referrer_attached,
            "recipient_paid_rub": recip_paid,
            "recipient_is_active": recip_paid >= min_active_rub,
        })

    return (
        participants,
        gift_passes,
        claimed_recipient_ids,
        gifts_converted_paid_count,
        gifts_converted_paid_rub,
    )


async def _fetch_new_event_users_analytics(
    session: AsyncSession,
    new_users: list[User],
    inviter_by_tg: dict[int, User],
    claimed_recipient_ids: set[int],
    paid_totals: dict[int, Any],
) -> tuple[tuple[int, int, int, int], list[dict[str, Any]]]:
    """Query unbounded acquisition counts during NY event and format recent new user rows."""
    gift_recipient_sq = select(NyEventClaim.gift_claimed_by_user_id).where(
        NyEventClaim.event_key == NY_EVENT_KEY,
        NyEventClaim.gift_token.is_not(None),
        NyEventClaim.gift_claimed_by_user_id.is_not(None),
    )
    is_gift_recipient = User.id.in_(gift_recipient_sq)
    new_users_agg = (
        await session.execute(
            select(
                func.count(User.id),
                func.count(User.id).filter(is_gift_recipient),
                func.count(User.id).filter(
                    ~is_gift_recipient,
                    User.referred_by.is_not(None),
                ),
                func.count(User.id).filter(
                    ~is_gift_recipient,
                    User.referred_by.is_(None),
                ),
            ).where(
                User.is_deleted.is_(False),
                User.created_at >= NY_EVENT_START_AT,
                User.created_at < NY_EVENT_END_AT,
            )
        )
    ).one()

    new_event_users: list[dict[str, Any]] = []
    for u in new_users:
        uid = int(u.id)
        if uid in claimed_recipient_ids:
            src = "ny_gift"
        elif u.referred_by is not None:
            src = "referral"
        else:
            src = "direct"
        inv_u = inviter_by_tg.get(int(u.referred_by)) if u.referred_by else None
        new_event_users.append({
            "user": _user_brief(u),
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "source": src,
            "inviter": _user_brief(inv_u),
            "real_paid_rub": paid_totals.get(uid, 0),
        })

    counts = (
        int(new_users_agg[0] or 0),
        int(new_users_agg[1] or 0),
        int(new_users_agg[2] or 0),
        int(new_users_agg[3] or 0),
    )
    return counts, new_event_users


async def get_admin_ny_event_details(session: AsyncSession) -> dict[str, Any]:
    """Return full NY2026 event analytics: funnel, prizes, participants, gift passes, clicks, new users."""
    from database.repositories.users_repo import get_real_paid_totals_batch

    summary = await get_admin_ny_event_stats(session)
    qual_ids = {
        int(uid) for uid in (await session.scalars(_qualified_user_ids_select())).all()
    }

    claims = (
        await session.scalars(
            select(NyEventClaim)
            .where(NyEventClaim.event_key == NY_EVENT_KEY)
            .order_by(
                func.coalesce(
                    NyEventClaim.box_opened_at,
                    NyEventClaim.gift_claimed_at,
                    NyEventClaim.gift_created_at,
                    NyEventClaim.wrapped_viewed_at,
                    NyEventClaim.created_at,
                ).desc()
            )
        )
    ).all()
    claims_by_uid = {int(c.user_id): c for c in claims}

    # New users who entered the bot since NY event start
    new_users = (
        await session.scalars(
            select(User)
            .where(
                User.is_deleted.is_(False),
                User.created_at >= NY_EVENT_START_AT,
                User.created_at < NY_EVENT_END_AT,
            )
            .order_by(User.created_at.desc(), User.id.desc())
            .limit(200)
        )
    ).all()

    # Recent /start nygift_<token> clicks (including failed/already_claimed/not_eligible)
    click_logs = (
        await session.scalars(
            select(AuditLog)
            .where(
                AuditLog.action == AdminAuditAction.NY_GIFT_CLICK,
                AuditLog.target_type == "ny_event_gift",
            )
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(80)
        )
    ).all()

    parsed_clicks: list[tuple[AuditLog, dict[str, Any]]] = []
    click_user_ids: set[int] = set()
    for log in click_logs:
        meta: dict[str, Any] = {}
        if log.details:
            try:
                raw = json.loads(log.details)
                if isinstance(raw, dict):
                    meta = raw
            except (TypeError, ValueError):
                meta = {}
        parsed_clicks.append((log, meta))
        if log.target_id:
            click_user_ids.add(int(log.target_id))
        if meta.get("sender_user_id"):
            with contextlib.suppress(TypeError, ValueError):
                click_user_ids.add(int(meta["sender_user_id"]))

    all_user_ids: set[int] = set(qual_ids) | set(claims_by_uid.keys()) | click_user_ids
    for c in claims:
        if c.gift_claimed_by_user_id:
            all_user_ids.add(int(c.gift_claimed_by_user_id))
    for u in new_users:
        all_user_ids.add(int(u.id))

    users_map: dict[int, User] = {}
    if all_user_ids:
        user_rows = (
            await session.scalars(select(User).where(User.id.in_(sorted(all_user_ids))))
        ).all()
        users_map = {int(u.id): u for u in user_rows}

    inviter_tg_ids = {
        int(u.referred_by) for u in new_users if u.referred_by is not None
    }
    inviter_by_tg: dict[int, User] = {}
    if inviter_tg_ids:
        inv_rows = (
            await session.scalars(
                select(User).where(User.telegram_id.in_(sorted(inviter_tg_ids)))
            )
        ).all()
        inviter_by_tg = {int(u.telegram_id): u for u in inv_rows}

    paid_totals = await get_real_paid_totals_batch(session, list(all_user_ids))

    prize_breakdown, avg_prize_rub = _compute_ny_prize_breakdown(claims)
    (
        participants,
        gift_passes,
        claimed_recipient_ids,
        gifts_converted_paid_count,
        gifts_converted_paid_rub,
    ) = _build_ny_participants_and_gifts(
        claims, claims_by_uid, qual_ids, users_map, paid_totals,
    )

    gift_clicks: list[dict[str, Any]] = []
    for log, meta in parsed_clicks:
        uid = int(log.target_id) if log.target_id else None
        sender_uid = None
        if meta.get("sender_user_id"):
            try:
                sender_uid = int(meta["sender_user_id"])
            except (TypeError, ValueError):
                sender_uid = None
        gift_clicks.append({
            "created_at": log.created_at.isoformat() if log.created_at else None,
            "status": str(meta.get("status") or "unknown"),
            "user": _user_brief(users_map.get(uid)) if uid else None,
            "sender": _user_brief(users_map.get(sender_uid)) if sender_uid else None,
        })

    (total_cnt, gift_cnt, ref_cnt, direct_cnt), new_event_users = (
        await _fetch_new_event_users_analytics(
            session, new_users, inviter_by_tg, claimed_recipient_ids, paid_totals,
        )
    )

    summary["avg_prize_rub"] = avg_prize_rub
    summary["gifts_converted_paid_count"] = gifts_converted_paid_count
    summary["gifts_converted_paid_rub"] = gifts_converted_paid_rub
    summary["new_users_total"] = total_cnt
    summary["new_users_via_gift"] = gift_cnt
    summary["new_users_via_referral"] = ref_cnt
    summary["new_users_direct"] = direct_cnt

    return {
        "summary": summary,
        "prize_breakdown": prize_breakdown,
        "participants": participants,
        "gift_passes": gift_passes,
        "gift_clicks": gift_clicks,
        "new_event_users": new_event_users,
    }


async def get_user_ny_event_admin_summary(
    session: AsyncSession,
    user_id: int,
) -> dict[str, Any] | None:
    """Compact NY2026 summary for admin user_detail view."""
    own_claim = await session.scalar(
        select(NyEventClaim).where(
            NyEventClaim.user_id == user_id,
            NyEventClaim.event_key == NY_EVENT_KEY,
        )
    )
    received_claim = await session.scalar(
        select(NyEventClaim).where(
            NyEventClaim.gift_claimed_by_user_id == user_id,
            NyEventClaim.event_key == NY_EVENT_KEY,
        )
    )
    if own_claim is None and received_claim is None:
        return None

    claimed_by_u = (
        await session.get(User, own_claim.gift_claimed_by_user_id)
        if (own_claim is not None and own_claim.gift_claimed_by_user_id)
        else None
    )
    received_from_u = (
        await session.get(User, received_claim.user_id)
        if received_claim is not None
        else None
    )
    return {
        "wrapped_viewed_at": (
            own_claim.wrapped_viewed_at.isoformat()
            if own_claim and own_claim.wrapped_viewed_at
            else None
        ),
        "box_prize_rub": (
            int(own_claim.box_prize_rub)
            if own_claim and own_claim.box_prize_rub is not None
            else None
        ),
        "box_opened_at": (
            own_claim.box_opened_at.isoformat()
            if own_claim and own_claim.box_opened_at
            else None
        ),
        "gift_created_at": (
            own_claim.gift_created_at.isoformat()
            if own_claim and own_claim.gift_created_at
            else None
        ),
        "gift_claimed": _is_gift_claimed(own_claim),
        "gift_claimed_at": (
            own_claim.gift_claimed_at.isoformat()
            if own_claim and own_claim.gift_claimed_at
            else None
        ),
        "gift_claimed_by": _user_brief(claimed_by_u),
        "received_gift_from": _user_brief(received_from_u),
        "received_gift_at": (
            received_claim.gift_claimed_at.isoformat()
            if received_claim and received_claim.gift_claimed_at
            else None
        ),
    }


def _build_launch_push_payload(cohort: str) -> tuple[str, str, str]:
    min_rub = int(REFERRAL_ACTIVE_MIN_TOPUP_RUB)
    min_prize = NY_EVENT_PRIZE_TABLE[0][0]
    max_prize = NY_EVENT_PRIZE_TABLE[-1][0]
    end_lower = NY_EVENT_END_LABEL.lower()
    if cohort == "recap":
        return (
            f"<b>Новогодние итоги {NY_EVENT_YEAR} и подарок уже доступны</b>\n\n"
            f"В кабинете ждут ваши итоги года в Just1k, новогодняя коробка с бонусом "
            f"от {min_prize} до {max_prize} ₽ на баланс и гостевой пропуск на {NY_EVENT_FRIEND_PASS_DAYS} дней для друга.\n\n"
            f"Акция действует {end_lower}.",
            f"Открыть итоги {NY_EVENT_YEAR}",
            "connect",
        )
    if cohort == "box":
        return (
            "<b>Новогодняя коробка уже ждёт вас</b>\n\n"
            f"Откройте подарок в кабинете. Внутри бонус от {min_prize} до {max_prize} ₽ на баланс "
            f"и гостевой пропуск на {NY_EVENT_FRIEND_PASS_DAYS} дней для друга.\n\n"
            f"Акция действует {end_lower}.",
            "Открыть подарок",
            "connect",
        )
    return (
        "<b>Новогодний подарок к заказу в Just1k</b>\n\n"
        f"Оформите тариф или пополните баланс от {min_rub} ₽ — "
        f"откроется новогодняя коробка с бонусом от {min_prize} до {max_prize} ₽ на баланс "
        f"и гостевой пропуск на {NY_EVENT_FRIEND_PASS_DAYS} дней для друга.\n\n"
        f"Акция действует {end_lower}.",
        "Выбрать тариф",
        "tariffs",
    )


async def maybe_send_ny_event_launch_notifications(
    bot: Any,
    current_time: datetime,
    *,
    shutdown_event: asyncio.Event | None = None,
) -> int:
    """Send a one-time resumable launch notification starting Dec 9 10:00 MSK while the event is active."""
    if (
        bot is None
        or current_time < NY_EVENT_LAUNCH_PUSH_AT
        or not is_within_ny_event_schedule(current_time)
    ):
        return 0
    if shutdown_event is not None and shutdown_event.is_set():
        return 0
    if _NY_EVENT_LAUNCH_IN_PROCESS_LOCK.locked():
        return 0

    from bot.keyboards.notifications import get_action_notification_keyboard
    from database.connection import session_scope
    from utils.rate_limiter import broadcast_send_limiter
    from utils.telegram import is_terminal_telegram_error, safe_send_message

    async with _NY_EVENT_LAUNCH_IN_PROCESS_LOCK:
        targets: list[tuple[int, int, str]] = []
        last_cursor_id = 0
        prev_retry_ids: set[int] = set()
        prev_sent_count = 0
        async with session_scope() as session:
            raw_allowed = await session.scalar(
                select(SystemSetting.value).where(
                    SystemSetting.key == NY_EVENT_SETTING_KEY
                )
            )
            if not _is_setting_allowed(raw_allowed):
                return 0

            locked = await session.scalar(
                select(func.pg_try_advisory_xact_lock(_NY_EVENT_LAUNCH_LOCK_KEY))
            )
            if not locked:
                return 0

            settings_rows = (
                await session.execute(
                    select(SystemSetting.key, SystemSetting.value).where(
                        SystemSetting.key.in_(
                            [
                                NY_EVENT_LAUNCH_NOTIFIED_KEY,
                                NY_EVENT_LAUNCH_CURSOR_KEY,
                                NY_EVENT_LAUNCH_RETRY_KEY,
                                NY_EVENT_LAUNCH_COUNT_KEY,
                            ]
                        )
                    )
                )
            ).all()
            settings_map = {str(k): v for k, v in settings_rows}
            already = settings_map.get(NY_EVENT_LAUNCH_NOTIFIED_KEY)
            if already and str(already).strip():
                return 0
            try:
                last_cursor_id = max(0, int(str(settings_map.get(NY_EVENT_LAUNCH_CURSOR_KEY) or "0").strip()))
            except ValueError:
                last_cursor_id = 0
            raw_retry = settings_map.get(NY_EVENT_LAUNCH_RETRY_KEY)
            raw_retry_str = str(raw_retry) if raw_retry else ""
            if raw_retry:
                try:
                    parsed_retry = json.loads(raw_retry_str)
                    if isinstance(parsed_retry, dict):
                        for k, v in parsed_retry.items():
                            if isinstance(v, bool):
                                continue
                            try:
                                uid_k = int(k)
                                att_v = int(v)
                            except (TypeError, ValueError):
                                continue
                            if uid_k <= 0 or att_v < 0:
                                continue
                            prev_retry_ids.add(uid_k)
                            _NY_EVENT_LAUNCH_RETRY_ATTEMPTS[uid_k] = max(
                                _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.get(uid_k, 0),
                                att_v,
                            )
                    elif isinstance(parsed_retry, list):
                        for x in parsed_retry:
                            if isinstance(x, int) and not isinstance(x, bool) and x > 0:
                                prev_retry_ids.add(int(x))
                                _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.setdefault(int(x), 0)
                except (ValueError, TypeError):
                    prev_retry_ids = set()
            try:
                prev_sent_count = max(0, int(str(settings_map.get(NY_EVENT_LAUNCH_COUNT_KEY) or "0").strip()))
            except ValueError:
                prev_sent_count = 0

            where_cursor = (
                or_(User.id > last_cursor_id, User.id.in_(sorted(prev_retry_ids)))
                if prev_retry_ids
                else (User.id > last_cursor_id)
            )
            user_rows = (
                await session.execute(
                    select(User.id, User.telegram_id, User.created_at)
                    .where(
                        User.is_deleted.is_(False),
                        User.is_bot_blocked.is_(False),
                        User.financial_hold.is_(False),
                        User.topup_blocked.is_(False),
                        where_cursor,
                    )
                    .order_by(User.id.asc())
                )
            ).all()
            if not user_rows:
                if last_cursor_id > 0 or prev_retry_ids:
                    await set_system_setting(
                        session,
                        key=NY_EVENT_LAUNCH_NOTIFIED_KEY,
                        value=current_time.isoformat(),
                        updated_by=0,
                    )
                    await session.execute(
                        delete(SystemSetting).where(
                            SystemSetting.key.in_([NY_EVENT_LAUNCH_CURSOR_KEY, NY_EVENT_LAUNCH_RETRY_KEY])
                        )
                    )
                return 0

            min_paid = Decimal(str(REFERRAL_ACTIVE_MIN_TOPUP_RUB))
            paid_ids_res = await session.execute(
                select(Order.user_id)
                .where(*_real_money_order_filter())
                .group_by(Order.user_id)
                .having(func.coalesce(func.sum(Order.amount_rub), 0) >= min_paid)
            )
            paid_user_ids = {int(r[0]) for r in paid_ids_res.all()}
            balances = await get_account_balances_batch(
                session, [int(r[0]) for r in user_rows]
            )

            for uid, tg_id, created_at in user_rows:
                uid_int = int(uid)
                bal = balances.get(uid_int)
                has_debt = bool(bal and bal.debt > 0)
                if has_debt:
                    continue
                is_qual = uid_int in paid_user_ids
                if is_qual and created_at is not None and created_at < NY_EVENT_START_AT:
                    cohort = "recap"
                elif is_qual:
                    cohort = "box"
                else:
                    cohort = "unpaid"
                targets.append((uid_int, int(tg_id), cohort))

            if not targets:
                await set_system_setting(
                    session,
                    key=NY_EVENT_LAUNCH_NOTIFIED_KEY,
                    value=current_time.isoformat(),
                    updated_by=0,
                )
                await session.execute(
                    delete(SystemSetting).where(
                        SystemSetting.key.in_([NY_EVENT_LAUNCH_CURSOR_KEY, NY_EVENT_LAUNCH_RETRY_KEY])
                    )
                )
                return 0

        run_sent_count = 0
        transient_fail_count = 0
        total_blocked_count = 0
        pending_blocked_ids: list[int] = []
        remaining_retry_ids: set[int] = {
            uid_int for uid_int, _tg, _c in targets if uid_int in prev_retry_ids
        }
        run_attempt_snapshots: dict[int, int | None] = {}
        has_new_cursor_targets = any(
            uid_int > last_cursor_id for uid_int, _tg, _c in targets
        )
        last_processed_user_id = last_cursor_id
        completed_all = True
        processed_since_checkpoint = 0

        def _serialize_retry_map(ids: set[int]) -> str:
            return json.dumps(
                {str(uid): int(_NY_EVENT_LAUNCH_RETRY_ATTEMPTS.get(uid, 0)) for uid in sorted(ids)}
            )

        async def _persist_launch_progress(*, finalized: bool) -> None:
            global _ny_event_launch_outage_streak
            nonlocal pending_blocked_ids, raw_retry_str
            batch_blocked = list(pending_blocked_ids)
            pending_blocked_ids = []
            total_sent = prev_sent_count + run_sent_count
            is_total_outage = (
                run_sent_count == 0
                and total_blocked_count == 0
                and transient_fail_count > 0
                and (
                    last_cursor_id == 0
                    or has_new_cursor_targets
                    or (prev_sent_count == 0 and len(targets) > 1)
                )
            )
            if is_total_outage:
                if finalized:
                    if _ny_event_launch_outage_streak < _NY_EVENT_LAUNCH_MAX_OUTAGE_ROLLBACKS:
                        _ny_event_launch_outage_streak += 1
                        for uid_snap, prior_attempts in run_attempt_snapshots.items():
                            if prior_attempts is None:
                                _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.pop(uid_snap, None)
                            else:
                                _NY_EVENT_LAUNCH_RETRY_ATTEMPTS[uid_snap] = prior_attempts
                        run_attempt_snapshots.clear()
                        logger.warning(
                            "NY2026 launch push had 0 delivered and %s transient failures (outage streak %s/%s); preserving cursor %s for retry",
                            transient_fail_count,
                            _ny_event_launch_outage_streak,
                            _NY_EVENT_LAUNCH_MAX_OUTAGE_ROLLBACKS,
                            last_cursor_id,
                        )
                        return
                    logger.warning(
                        "NY2026 launch push exceeded %s consecutive total-outage rollbacks; advancing retry attempts for %s failed targets",
                        _NY_EVENT_LAUNCH_MAX_OUTAGE_ROLLBACKS,
                        transient_fail_count,
                    )
                elif _ny_event_launch_outage_streak < _NY_EVENT_LAUNCH_MAX_OUTAGE_ROLLBACKS:
                    return
            else:
                _ny_event_launch_outage_streak = 0

            total_transient_only = (
                run_sent_count == 0
                and total_blocked_count == 0
                and transient_fail_count > 0
                and (not completed_all or bool(remaining_retry_ids))
            )
            all_done = (
                finalized
                and completed_all
                and not remaining_retry_ids
                and not total_transient_only
            )
            async with session_scope() as session:
                if batch_blocked:
                    await session.execute(
                        update(User)
                        .where(User.id.in_(batch_blocked))
                        .values(is_bot_blocked=True)
                    )
                if total_transient_only:
                    shrunk_prev_retry_ids = prev_retry_ids & remaining_retry_ids
                    serialized_retry = (
                        _serialize_retry_map(shrunk_prev_retry_ids) if shrunk_prev_retry_ids else ""
                    )
                    if shrunk_prev_retry_ids != prev_retry_ids or serialized_retry != raw_retry_str:
                        if shrunk_prev_retry_ids:
                            await set_system_setting(
                                session,
                                key=NY_EVENT_LAUNCH_RETRY_KEY,
                                value=serialized_retry,
                                updated_by=0,
                            )
                        else:
                            await session.execute(
                                delete(SystemSetting).where(
                                    SystemSetting.key == NY_EVENT_LAUNCH_RETRY_KEY
                                )
                            )
                        raw_retry_str = serialized_retry
                else:
                    await set_system_setting(
                        session,
                        key=NY_EVENT_LAUNCH_COUNT_KEY,
                        value=str(total_sent),
                        updated_by=0,
                    )
                    if all_done:
                        await set_system_setting(
                            session,
                            key=NY_EVENT_LAUNCH_NOTIFIED_KEY,
                            value=current_time.isoformat(),
                            updated_by=0,
                        )
                        await session.execute(
                            delete(SystemSetting).where(
                                SystemSetting.key.in_([NY_EVENT_LAUNCH_CURSOR_KEY, NY_EVENT_LAUNCH_RETRY_KEY])
                            )
                        )
                    else:
                        if last_processed_user_id > last_cursor_id:
                            await set_system_setting(
                                session,
                                key=NY_EVENT_LAUNCH_CURSOR_KEY,
                                value=str(last_processed_user_id),
                                updated_by=0,
                            )
                        if remaining_retry_ids:
                            serialized_retry = _serialize_retry_map(remaining_retry_ids)
                            await set_system_setting(
                                session,
                                key=NY_EVENT_LAUNCH_RETRY_KEY,
                                value=serialized_retry,
                                updated_by=0,
                            )
                            raw_retry_str = serialized_retry
                        elif prev_retry_ids:
                            await session.execute(
                                delete(SystemSetting).where(
                                    SystemSetting.key == NY_EVENT_LAUNCH_RETRY_KEY
                                )
                            )
                            raw_retry_str = ""

            if total_transient_only:
                shrunk_prev_retry_ids = prev_retry_ids & remaining_retry_ids
                if shrunk_prev_retry_ids != prev_retry_ids:
                    dropped_persisted = prev_retry_ids - shrunk_prev_retry_ids
                    prev_retry_ids.intersection_update(shrunk_prev_retry_ids)
                    for dropped_id in dropped_persisted:
                        _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.pop(dropped_id, None)
                if finalized:
                    logger.warning(
                        "NY2026 launch push had 0 delivered and %s transient failures; preserving cursor %s for retry",
                        transient_fail_count,
                        last_cursor_id,
                    )
                return

            if all_done:
                prev_retry_ids.clear()
                _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.clear()
                _ny_event_launch_outage_streak = 0
            else:
                prev_retry_ids.clear()
                prev_retry_ids.update(remaining_retry_ids)
                for tracked_id in list(_NY_EVENT_LAUNCH_RETRY_ATTEMPTS):
                    if tracked_id <= last_processed_user_id and tracked_id not in remaining_retry_ids:
                        _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.pop(tracked_id, None)

        def _record_transient_failure(
            uid_val: int, tg_val: int, err: Exception | None = None
        ) -> None:
            nonlocal transient_fail_count, completed_all
            transient_fail_count += 1
            if uid_val not in run_attempt_snapshots:
                run_attempt_snapshots[uid_val] = _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.get(uid_val)
            attempts = _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.get(uid_val, 0) + 1
            if attempts >= _NY_EVENT_LAUNCH_MAX_RETRY_ATTEMPTS:
                _NY_EVENT_LAUNCH_RETRY_ATTEMPTS[uid_val] = attempts
                remaining_retry_ids.discard(uid_val)
                logger.warning(
                    "NY2026 launch push dropped user_id=%s after %s transient failures%s",
                    uid_val,
                    attempts,
                    f": {err}" if err is not None else "",
                )
            else:
                _NY_EVENT_LAUNCH_RETRY_ATTEMPTS[uid_val] = attempts
                completed_all = False
                remaining_retry_ids.add(uid_val)
                if err is not None:
                    logger.warning(
                        "Failed to send NY2026 launch push to %s (attempt %s/%s): %s",
                        tg_val,
                        attempts,
                        _NY_EVENT_LAUNCH_MAX_RETRY_ATTEMPTS,
                        err,
                    )

        try:
            for uid_int, tg_id, cohort in targets:
                if shutdown_event is not None and shutdown_event.is_set():
                    completed_all = False
                    logger.info(
                        "NY2026 launch notification interrupted by shutdown after %s/%s (cursor=%s)",
                        run_sent_count,
                        len(targets),
                        last_processed_user_id,
                    )
                    break
                if _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.get(uid_int, 0) >= _NY_EVENT_LAUNCH_MAX_RETRY_ATTEMPTS:
                    remaining_retry_ids.discard(uid_int)
                    if uid_int > last_processed_user_id:
                        last_processed_user_id = uid_int
                    continue
                msg_text, btn_text, tab_name = _build_launch_push_payload(cohort)
                try:
                    await broadcast_send_limiter.acquire()
                    sent_id = await safe_send_message(
                        bot,
                        tg_id,
                        msg_text,
                        reply_markup=get_action_notification_keyboard(btn_text, tab=tab_name),
                        parse_mode="HTML",
                        raise_forbidden=True,
                    )
                    if sent_id is not None:
                        run_sent_count += 1
                        remaining_retry_ids.discard(uid_int)
                        _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.pop(uid_int, None)
                    else:
                        _record_transient_failure(uid_int, tg_id)
                except Exception as exc:
                    if is_terminal_telegram_error(exc):
                        pending_blocked_ids.append(uid_int)
                        total_blocked_count += 1
                        remaining_retry_ids.discard(uid_int)
                        _NY_EVENT_LAUNCH_RETRY_ATTEMPTS.pop(uid_int, None)
                    else:
                        _record_transient_failure(uid_int, tg_id, exc)
                if uid_int > last_processed_user_id:
                    last_processed_user_id = uid_int
                processed_since_checkpoint += 1
                if processed_since_checkpoint >= 25:
                    processed_since_checkpoint = 0
                    try:
                        await _persist_launch_progress(finalized=False)
                    except Exception as ckpt_exc:
                        logger.warning(
                            "Failed to checkpoint NY2026 launch progress: %s", ckpt_exc
                        )
        except BaseException:
            completed_all = False
            raise
        finally:
            try:
                await _persist_launch_progress(finalized=True)
            except Exception as persist_exc:
                logger.warning("Failed to persist NY2026 launch results: %s", persist_exc)

        logger.info(
            "NY2026 launch notification run done: sent=%s total_sent=%s blocked=%s remaining_batch=%s completed=%s",
            run_sent_count,
            prev_sent_count + run_sent_count,
            total_blocked_count,
            len(targets),
            completed_all,
        )
        return run_sent_count
