"""Domain service for the New Year 2026 seasonal event, bonus gift box, and friend guest pass."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import logging
import re
import secrets
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import (
    NY_EVENT_FRIEND_PASS_DAYS,
    NY_EVENT_FRIEND_PASS_DEVICES,
    NY_EVENT_GIFT_PREFIX,
    NY_EVENT_KEY,
    NY_EVENT_PRIZE_TABLE,
    NY_EVENT_SETTING_KEY,
    NY_EVENT_YEAR,
    REFERRAL_ACTIVE_MIN_TOPUP_RUB,
    STANDARD_PLANS,
    WHITE_INTERNET_BASE_PRICE_RUB,
    WHITE_INTERNET_TOPUP_PACKS,
)
from config.enums import AdminAuditAction, OrderStatus
from database.models import (
    NyEventClaim,
    Order,
    User,
    UserDevice,
    VlessSubscription,
    WhiteInternetSubscription,
)
from database.repositories.account_ledger_repo import (
    create_admin_adjustment,
    get_account_balance,
    lock_account_user,
)
from database.repositories.system_settings_repo import get_system_setting
from database.repositories.users_repo import get_user_active_referrals_count
from services.subscription import SubscriptionService
from utils.datetime_helpers import now_utc

logger = logging.getLogger(__name__)

_GIFT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,24}$")

_MONTHS_NOM: tuple[str, ...] = (
    "",
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)

_MONTHS_GEN: tuple[str, ...] = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


@dataclass(frozen=True)
class FriendGiftClaimResult:
    status: str  # "claimed" | "event_disabled" | "not_found" | "already_claimed" | "self_claim" | "not_eligible"
    days: int = NY_EVENT_FRIEND_PASS_DAYS
    device_limit: int = NY_EVENT_FRIEND_PASS_DEVICES
    referrer_attached: bool = False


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
            "weight": weight,
            "tier": tier,
            "label": label,
            "note": _prize_note_for_amount(rub),
        }
        for rub, weight, tier, label in NY_EVENT_PRIZE_TABLE
    ]


def _prize_meta(rub: int) -> dict[str, Any]:
    for amount, weight, tier, label in NY_EVENT_PRIZE_TABLE:
        if amount == rub:
            return {
                "rub": amount,
                "weight": weight,
                "tier": tier,
                "label": label,
                "note": _prize_note_for_amount(amount),
            }
    return {
        "rub": rub,
        "weight": 0,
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


async def is_ny_event_enabled(session: AsyncSession) -> bool:
    raw = await get_system_setting(session, NY_EVENT_SETTING_KEY, "false")
    return str(raw or "").strip().lower() in ("true", "1", "yes", "on")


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
        return "Хранитель стабильности"
    if paid_orders >= 2:
        return "Постоянный участник"
    return "Надёжный старт"


def _format_joined_labels(created_at: datetime | None, fallback_now: datetime) -> tuple[str, str, str]:
    dt = created_at or fallback_now
    month_idx = max(1, min(12, dt.month))
    return (
        dt.strftime("%d.%m.%Y"),
        f"{_MONTHS_NOM[month_idx]} {dt.year}",
        f"{_MONTHS_GEN[month_idx]} {dt.year}",
    )


def _build_gift_link(bot_username: str, token: str | None) -> str | None:
    if not token:
        return None
    clean_bot = (bot_username or "").strip().lstrip("@")
    if not clean_bot:
        return None
    return f"https://t.me/{clean_bot}?start={NY_EVENT_GIFT_PREFIX}{token}"


async def get_user_ny_event_state(
    session: AsyncSession,
    user: User,
    *,
    bot_username: str,
    debt_rub: Decimal,
    devices_count: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build complete NY2026 event state for the user dashboard."""
    enabled = await is_ny_event_enabled(session)
    if not enabled:
        return {"enabled": False}

    ref_now = now or now_utc()
    min_paid_rub = int(REFERRAL_ACTIVE_MIN_TOPUP_RUB)
    qualified = await _is_user_qualified(session, user, debt_rub=debt_rub)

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
        "event_year": NY_EVENT_YEAR,
        "next_year": NY_EVENT_YEAR + 1,
        "qualified": qualified,
        "min_paid_rub": min_paid_rub,
        "friend_pass_days": NY_EVENT_FRIEND_PASS_DAYS,
        "friend_pass_devices": NY_EVENT_FRIEND_PASS_DEVICES,
        "prize_table": serialize_prize_table(),
        "box_opened": box_prize_rub is not None,
        "box_prize": _prize_meta(box_prize_rub) if box_prize_rub is not None else None,
        "gift_token": gift_token,
        "gift_link": _build_gift_link(bot_username, gift_token),
        "gift_claimed": bool(claim and claim.gift_claimed_by_user_id is not None),
        "stats": None,
    }

    if not qualified:
        return payload

    created_at = user.created_at or ref_now
    days_with_us = max(1, (ref_now - created_at).days)
    joined_date, joined_month, joined_since = _format_joined_labels(created_at, ref_now)

    total_users = int(
        await session.scalar(
            select(func.count(User.id)).where(User.is_deleted.is_(False))
        )
        or 1
    )
    later_users = int(
        await session.scalar(
            select(func.count(User.id)).where(
                User.is_deleted.is_(False),
                User.created_at > created_at,
            )
        )
        or 0
    )
    percentile = max(5, min(99, round((later_users / max(1, total_users)) * 100)))

    std_bytes = max(0, int(user.total_traffic_bytes or 0))
    wi_bytes = max(0, int(user.total_wi_traffic_bytes or 0))
    total_bytes = std_bytes + wi_bytes
    traffic_gb = round(total_bytes / (1024 ** 3), 1)
    std_share_pct = round((std_bytes / total_bytes) * 100) if total_bytes > 0 else 78

    paid_orders = int(
        await session.scalar(
            select(func.count(Order.id)).where(
                Order.user_id == user.id,
                Order.status == OrderStatus.PAID,
            )
        )
        or 0
    )
    active_friends = await get_user_active_referrals_count(session, user.telegram_id)

    club_traffic_gb = 0.0
    club_devices_count = 0
    if traffic_gb <= 0 and devices_count == 0:
        club_bytes = int(
            await session.scalar(
                select(
                    func.coalesce(
                        func.sum(
                            func.coalesce(User.total_traffic_bytes, 0)
                            + func.coalesce(User.total_wi_traffic_bytes, 0)
                        ),
                        0,
                    )
                ).where(User.is_deleted.is_(False))
            )
            or 0
        )
        club_traffic_gb = round(club_bytes / (1024 ** 3), 1)
        club_devices_count = int(
            await session.scalar(select(func.count(UserDevice.id))) or 0
        )

    payload["stats"] = {
        "days_with_us": days_with_us,
        "joined_date": joined_date,
        "joined_month": joined_month,
        "joined_since": joined_since,
        "percentile": percentile,
        "traffic_gb": traffic_gb,
        "std_share_pct": std_share_pct,
        "devices_count": devices_count,
        "paid_orders": paid_orders,
        "active_friends": active_friends,
        "title": _resolve_user_title(days_with_us, paid_orders, active_friends),
        "club_traffic_gb": club_traffic_gb,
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
        "gift_claimed": claim.gift_claimed_by_user_id is not None,
    }


async def claim_friend_gift_pass(
    session: AsyncSession,
    token: str,
    recipient: User,
) -> FriendGiftClaimResult:
    """Atomically claim a 7-day Standard guest pass for a brand-new user via /start."""
    if not await is_ny_event_enabled(session):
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
    if claim.gift_claimed_by_user_id is not None:
        return FriendGiftClaimResult(status="already_claimed")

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

    referrer_attached = False
    sender = await session.get(User, claim.user_id)
    if sender is not None and locked_recipient.referred_by is None:
        is_valid_ref = await SubscriptionService._validate_referral(
            session, locked_recipient.telegram_id, sender.telegram_id
        )
        if is_valid_ref:
            locked_recipient.referred_by = sender.telegram_id
            locked_recipient.is_newly_referred = True
            referrer_attached = True
            from services.audit_service import AuditService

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
    return FriendGiftClaimResult(
        status="claimed",
        days=NY_EVENT_FRIEND_PASS_DAYS,
        device_limit=NY_EVENT_FRIEND_PASS_DEVICES,
        referrer_attached=referrer_attached,
    )


async def get_admin_ny_event_stats(session: AsyncSession) -> dict[str, Any]:
    """Return live NY2026 counters for the neutral Admin Overview card."""
    enabled = await is_ny_event_enabled(session)
    min_paid = Decimal(str(REFERRAL_ACTIVE_MIN_TOPUP_RUB))

    qualified_subq = (
        select(Order.user_id)
        .join(User, User.id == Order.user_id)
        .where(
            User.is_deleted.is_(False),
            User.financial_hold.is_(False),
            *_real_money_order_filter(),
        )
        .group_by(Order.user_id)
        .having(func.coalesce(func.sum(Order.amount_rub), 0) >= min_paid)
        .subquery()
    )
    qualified_total = int(
        await session.scalar(select(func.count()).select_from(qualified_subq)) or 0
    )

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

    return {
        "enabled": enabled,
        "event_year": NY_EVENT_YEAR,
        "min_paid_rub": int(REFERRAL_ACTIVE_MIN_TOPUP_RUB),
        "qualified_total": qualified_total,
        "views": int(row[0] or 0),
        "boxes_opened": int(row[1] or 0),
        "bonus_total_rub": int(row[2] or 0),
        "gifts_created": int(row[3] or 0),
        "gifts_claimed": int(row[4] or 0),
    }
