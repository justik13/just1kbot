"""Domain service for the New Year 2026 seasonal event, bonus gift box, and friend guest pass."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import re
import secrets
from typing import Any

from cachetools import TTLCache
from sqlalchemy import and_, func, or_, select, update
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

_NY_EVENT_LAUNCH_LOCK_KEY = 20261210

_GIFT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,24}$")
_CLUB_STATS_CACHE: TTLCache[str, tuple[float, float, float, int]] = TTLCache(
    maxsize=4, ttl=300
)
_QUALIFIED_TOTAL_CACHE: TTLCache[str, int] = TTLCache(maxsize=4, ttl=60)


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
    """Winter visual theme starts on Dec 10 MSK and stays on until manually disabled."""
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
    """Users registered before Dec 10 with >= 67 RUB paid get full 2026 Wrapped."""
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
        post_event_payload: dict[str, Any] = {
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
                expires_at = claim.gift_created_at + timedelta(
                    days=NY_EVENT_FRIEND_PASS_CLAIM_TTL_DAYS
                )
                if ref_now <= expires_at:
                    gift_link = _build_gift_link(bot_username, claim.gift_token)
                    if gift_link:
                        post_event_payload.update({
                            "event_year": NY_EVENT_YEAR,
                            "friend_pass_days": NY_EVENT_FRIEND_PASS_DAYS,
                            "gift_token": claim.gift_token,
                            "gift_link": gift_link,
                            "gift_claimed": False,
                            "gift_expires_at": expires_at.isoformat(),
                        })
        return post_event_payload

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

    club_traffic_gb = 0.0
    club_std_gb = 0.0
    club_wi_gb = 0.0
    club_devices_count = 0
    if total_bytes <= 0 and devices_count == 0:
        cached_club = _CLUB_STATS_CACHE.get(NY_EVENT_KEY)
        if cached_club is not None:
            club_traffic_gb, club_std_gb, club_wi_gb, club_devices_count = cached_club
        else:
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
            _CLUB_STATS_CACHE[NY_EVENT_KEY] = (
                club_traffic_gb,
                club_std_gb,
                club_wi_gb,
                club_devices_count,
            )

    payload["stats"] = {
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
    return payload


async def mark_wrapped_viewed(session: AsyncSession, user: User) -> bool:
    if not await is_ny_event_enabled(session):
        return False
    bal = await get_account_balance(session, user_id=user.id)
    if not await _is_user_qualified(session, user, debt_rub=bal.debt):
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


async def claim_friend_gift_pass(
    session: AsyncSession,
    token: str,
    recipient: User,
) -> FriendGiftClaimResult:
    """Atomically claim a 7-day Standard guest pass for a brand-new user via /start."""
    ref_now = now_utc()
    if ref_now < NY_EVENT_START_AT or not await is_ny_event_allowed(session):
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
        return FriendGiftClaimResult(status="self_claim")
    if _is_gift_claimed(claim):
        if claim.gift_claimed_by_user_id == recipient.id:
            return FriendGiftClaimResult(status="already_claimed_by_self")
        return FriendGiftClaimResult(status="already_claimed")

    within_ttl = bool(
        claim.gift_created_at is not None
        and ref_now
        <= claim.gift_created_at + timedelta(days=NY_EVENT_FRIEND_PASS_CLAIM_TTL_DAYS)
    )
    if not is_within_ny_event_schedule(ref_now) and not within_ttl:
        return FriendGiftClaimResult(status="event_disabled")

    locked_recipient = await lock_account_user(session, recipient.id)
    if locked_recipient.financial_hold or locked_recipient.is_deleted:
        return FriendGiftClaimResult(status="not_eligible")

    already_claimed_any = await session.scalar(
        select(NyEventClaim.id).where(
            NyEventClaim.event_key == NY_EVENT_KEY,
            NyEventClaim.gift_claimed_by_user_id == locked_recipient.id,
        )
    )
    if already_claimed_any is not None:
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
        return FriendGiftClaimResult(status="not_eligible")

    sender = await session.get(User, claim.user_id)
    if sender is None or sender.is_deleted or sender.financial_hold:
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
    return FriendGiftClaimResult(
        status="claimed",
        days=NY_EVENT_FRIEND_PASS_DAYS,
        device_limit=NY_EVENT_FRIEND_PASS_DEVICES,
        referrer_attached=referrer_attached,
        sender_telegram_id=sender.telegram_id if not sender.is_bot_blocked else None,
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
        status_label = "Ждёт 10 дек"
    else:
        status_label = "Завершён"
    if not theme_allowed:
        theme_status_label = "Выключена"
    elif theme_enabled:
        theme_status_label = "Активна"
    else:
        theme_status_label = "Ждёт 10 дек"

    cached_qual = _QUALIFIED_TOTAL_CACHE.get(NY_EVENT_KEY)
    if cached_qual is not None:
        qualified_total = cached_qual
    else:
        min_paid = Decimal(str(REFERRAL_ACTIVE_MIN_TOPUP_RUB))
        debt_subq = (
            select(AccountLedgerEntry.user_id)
            .where(AccountLedgerEntry.bucket == "real")
            .group_by(AccountLedgerEntry.user_id)
            .having(func.coalesce(func.sum(AccountLedgerEntry.amount), 0) < 0)
        )
        qualified_subq = (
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
            .subquery()
        )
        qualified_total = int(
            await session.scalar(select(func.count()).select_from(qualified_subq)) or 0
        )
        _QUALIFIED_TOTAL_CACHE[NY_EVENT_KEY] = qualified_total

    row = (
        await session.execute(
            select(
                func.count(NyEventClaim.id).filter(NyEventClaim.wrapped_viewed_at.is_not(None)),
                func.count(NyEventClaim.id).filter(NyEventClaim.box_opened_at.is_not(None)),
                func.coalesce(func.sum(NyEventClaim.box_prize_rub), 0),
                func.count(NyEventClaim.id).filter(NyEventClaim.gift_token.is_not(None)),
                func.count(NyEventClaim.id).filter(NyEventClaim.gift_claimed_at.is_not(None)),
            ).where(NyEventClaim.event_key == NY_EVENT_KEY)
        )
    ).one()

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
        launch_status_label = "ждёт 10 дек 10:00 МСК"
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
        "boxes_opened": int(row[1] or 0),
        "bonus_total_rub": int(row[2] or 0),
        "gifts_created": int(row[3] or 0),
        "gifts_claimed": int(row[4] or 0),
        "launch_notified_at": launch_notified_at,
        "launch_notified_count": launch_notified_count,
        "launch_status_label": launch_status_label,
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
        f"Оформите тариф или пополните баланс от {min_rub} ₽ {end_lower}. "
        f"Откроется новогодняя коробка с бонусом от {min_prize} до {max_prize} ₽ на баланс "
        f"и гостевой пропуск на {NY_EVENT_FRIEND_PASS_DAYS} дней для друга.",
        "Выбрать тариф",
        "tariffs",
    )


async def maybe_send_ny_event_launch_notifications(
    bot: Any,
    current_time: datetime,
    *,
    shutdown_event: asyncio.Event | None = None,
) -> int:
    """Send a one-time launch notification starting Dec 10 10:00 MSK while the event is active."""
    if (
        bot is None
        or current_time < NY_EVENT_LAUNCH_PUSH_AT
        or not is_within_ny_event_schedule(current_time)
    ):
        return 0
    if shutdown_event is not None and shutdown_event.is_set():
        return 0

    from bot.keyboards.notifications import get_action_notification_keyboard
    from database.connection import session_scope
    from utils.rate_limiter import transactional_send_limiter
    from utils.telegram import is_terminal_telegram_error, safe_send_message

    targets: list[tuple[int, int, str]] = []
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

        already = await session.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == NY_EVENT_LAUNCH_NOTIFIED_KEY
            )
        )
        if already and str(already).strip():
            return 0

        user_rows = (
            await session.execute(
                select(User.id, User.telegram_id, User.created_at)
                .where(
                    User.is_deleted.is_(False),
                    User.is_bot_blocked.is_(False),
                    User.financial_hold.is_(False),
                )
                .order_by(User.id.asc())
            )
        ).all()
        if not user_rows:
            return 0

        await set_system_setting(
            session,
            key=NY_EVENT_LAUNCH_NOTIFIED_KEY,
            value=current_time.isoformat(),
            updated_by=0,
        )
        await set_system_setting(
            session,
            key=NY_EVENT_LAUNCH_COUNT_KEY,
            value="0",
            updated_by=0,
        )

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
            is_qual = (uid_int in paid_user_ids) and not has_debt
            if is_qual and created_at is not None and created_at < NY_EVENT_START_AT:
                cohort = "recap"
            elif is_qual:
                cohort = "box"
            else:
                cohort = "unpaid"
            targets.append((uid_int, int(tg_id), cohort))

    sent_count = 0
    blocked_user_ids: list[int] = []

    async def _persist_launch_results() -> None:
        async with session_scope() as session:
            if blocked_user_ids:
                await session.execute(
                    update(User)
                    .where(User.id.in_(blocked_user_ids))
                    .values(is_bot_blocked=True)
                )
            await set_system_setting(
                session,
                key=NY_EVENT_LAUNCH_COUNT_KEY,
                value=str(sent_count),
                updated_by=0,
            )

    try:
        for uid_int, tg_id, cohort in targets:
            if shutdown_event is not None and shutdown_event.is_set():
                logger.info(
                    "NY2026 launch notification interrupted by shutdown after %s/%s",
                    sent_count,
                    len(targets),
                )
                break
            msg_text, btn_text, tab_name = _build_launch_push_payload(cohort)
            try:
                await transactional_send_limiter.acquire()
                sent_id = await safe_send_message(
                    bot,
                    tg_id,
                    msg_text,
                    reply_markup=get_action_notification_keyboard(btn_text, tab=tab_name),
                    parse_mode="HTML",
                    raise_forbidden=True,
                )
                if sent_id is not None:
                    sent_count += 1
            except Exception as exc:
                if is_terminal_telegram_error(exc):
                    blocked_user_ids.append(uid_int)
                else:
                    logger.warning(
                        "Failed to send NY2026 launch push to %s: %s", tg_id, exc
                    )
    finally:
        try:
            await _persist_launch_results()
        except Exception as persist_exc:
            logger.warning("Failed to persist NY2026 launch results: %s", persist_exc)

    logger.info(
        "NY2026 launch notification complete: sent=%s blocked=%s total=%s",
        sent_count,
        len(blocked_user_ids),
        len(targets),
    )
    return sent_count
