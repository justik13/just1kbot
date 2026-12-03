from datetime import timedelta

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from config.constants import (
    REFERRAL_ACTIVE_MIN_TOPUP_RUB,
)
from config.enums import (
    OrderStatus,
    WhiteInternetProvisioningStatus,
    WhiteInternetStatus,
)
from database.models import (
    Order,
    User,
    VlessSubscription,
    WhiteInternetSubscription,
)
from utils.datetime_helpers import now_utc

MAX_INT32 = 2_147_483_647
MAX_INT64 = 9_223_372_036_854_775_807


async def get_user_by_telegram_id(
    session: AsyncSession, telegram_id: int
) -> User | None:
    if not isinstance(telegram_id, int) or telegram_id < 1 or telegram_id > MAX_INT64:
        return None
    stmt = select(User).where(
        User.telegram_id == telegram_id,
        User.is_deleted.is_(False),
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_user_by_telegram_id_any(
    session: AsyncSession, telegram_id: int
) -> User | None:
    """
    Ищет пользователя включая soft-deleted.
    Используется для безопасного восстановления и предотвращения unique constraint.
    """
    if not isinstance(telegram_id, int) or telegram_id < 1 or telegram_id > MAX_INT64:
        return None
    stmt = select(User).where(User.telegram_id == telegram_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_user_by_id(
    session: AsyncSession, user_id: int
) -> User | None:
    """Retrieve user by database primary key ID."""
    if not isinstance(user_id, int) or user_id < 1 or user_id > MAX_INT32:
        return None
    stmt = select(User).where(User.id == user_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def create_user(
    session: AsyncSession,
    telegram_id: int,
    username: str = None,
    first_name: str = None,
    referred_by: int = None,
) -> User:
    user = User(
        telegram_id=telegram_id,
        username=username,
        first_name=first_name,
        referred_by=referred_by,
    )
    try:
        async with session.begin_nested():
            session.add(user)
            await session.flush()
        await session.refresh(user)
        return user
    except IntegrityError:
        existing = await get_user_by_telegram_id_any(session, telegram_id)
        if existing is not None:
            return existing
        raise


async def get_user_referrals_count(session: AsyncSession, telegram_id: int) -> int:
    if not isinstance(telegram_id, int) or telegram_id < 1 or telegram_id > MAX_INT64:
        return 0
    stmt = (
        select(func.count(User.id))
        .where(User.referred_by == telegram_id, User.is_deleted.is_(False))
    )
    result = await session.scalar(stmt)
    return result or 0


async def get_user_referrals_paginated(
    session: AsyncSession,
    telegram_id: int,
    page: int = 1,
    per_page: int = 10,
) -> tuple[list[User], int, int]:
    """Return (items, total_count, normalized_page)."""
    if not isinstance(telegram_id, int) or telegram_id < 1 or telegram_id > MAX_INT64:
        return [], 0, 1
    count = await get_user_referrals_count(session, telegram_id)
    if count == 0:
        return [], 0, 1

    per_page = min(max(1, per_page), 100)
    total_pages = max(1, (count + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page

    stmt = (
        select(User)
        .where(User.referred_by == telegram_id, User.is_deleted.is_(False))
        .order_by(User.created_at.desc(), User.id.desc())
        .offset(offset)
        .limit(per_page)
    )
    result = await session.execute(stmt)
    return result.scalars().all(), count, page


def _referral_paid_activity_condition(referral) -> object:
    """Qualifying paid activity: real-money order >= REFERRAL_ACTIVE_MIN_TOPUP_RUB.

    Matches paid orders with `service_type == 'topup'` (standard balance top-up)
    or `payment_method != 'wallet'` (direct external gateway purchase). Wallet
    orders for non-topup services are excluded so gifted roubles cannot
    activate referrals.
    """
    qualifying_order = (
        select(Order.id)
        .where(
            Order.user_id == referral.id,
            Order.status == "paid",
            Order.amount_rub >= REFERRAL_ACTIVE_MIN_TOPUP_RUB,
            or_(
                Order.service_type == "topup",
                Order.payment_method != "wallet",
            ),
        )
        .exists()
    )
    return qualifying_order


async def get_user_active_referrals_count(
    session: AsyncSession, telegram_id: int
) -> int:
    """Return count of referred users with qualifying paid activity (≥ threshold).

    Each referral counts at most once: repeat payments earn the referrer a
    percentage but never increment this counter.
    """
    if not isinstance(telegram_id, int) or telegram_id < 1 or telegram_id > MAX_INT64:
        return 0
    stmt = (
        select(func.count(User.id)).where(
            User.referred_by == telegram_id,
            User.is_deleted.is_(False),
            _referral_paid_activity_condition(User),
        )
    )
    result = await session.scalar(stmt)
    return int(result or 0)


async def get_referral_leaderboard(
    session: AsyncSession, limit: int = 5
) -> list[tuple[int, int]]:
    """Return top referrers by count of active referred users [(telegram_id, active_count), ...]."""
    limit = max(1, min(limit, 50))
    referrer = aliased(User)
    referral = aliased(User)

    stmt = (
        select(referrer.telegram_id, func.count(func.distinct(referral.id)).label("active_count"))
        .join(referral, referral.referred_by == referrer.telegram_id)
        .where(
            referrer.is_deleted.is_(False),
            referral.is_deleted.is_(False),
            _referral_paid_activity_condition(referral),
        )
        .group_by(referrer.telegram_id)
        .order_by(text("active_count DESC"), referrer.telegram_id.asc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [(int(row[0]), int(row[1])) for row in rows]


async def get_user_referral_rank(
    session: AsyncSession, telegram_id: int
) -> tuple[int | None, int]:
    """Return (rank, active_count) for the user. Rank is 1-indexed, or None if active_count == 0."""
    active_count = await get_user_active_referrals_count(session, telegram_id)
    if active_count == 0:
        return None, 0

    referrer = aliased(User)
    referral = aliased(User)

    subq = (
        select(
            referrer.telegram_id.label("tid"),
            func.count(func.distinct(referral.id)).label("cnt"),
        )
        .join(referral, referral.referred_by == referrer.telegram_id)
        .where(
            referrer.is_deleted.is_(False),
            referral.is_deleted.is_(False),
            _referral_paid_activity_condition(referral),
        )
        .group_by(referrer.telegram_id)
        .subquery()
    )

    rank_stmt = select(func.count(subq.c.tid)).where(
        or_(
            subq.c.cnt > active_count,
            and_(subq.c.cnt == active_count, subq.c.tid < telegram_id),
        )
    )
    higher_count = (await session.scalar(rank_stmt)) or 0
    return int(higher_count + 1), active_count


async def is_eligible_for_referral_first_discount(
    session: AsyncSession, user_id: int
) -> bool:
    """Check if user was referred by someone and hasn't paid for any tariff yet.

    Balance top-ups neither grant the discount nor burn eligibility for it:
    the 25% welcome discount applies to the first tariff order only.
    """
    user = await session.get(User, user_id)
    if (
        not user
        or not hasattr(user, "referred_by")
        or user.referred_by is None
        or user.referred_by == getattr(user, "telegram_id", None)
    ):
        return False

    discount_used_cond = or_(
        Order.metadata_["is_referral_discount"].astext == "true",
        Order.metadata_["referral_discount_applied"].astext == "true",
    )
    paid_orders = await session.scalar(
        select(func.count(Order.id)).where(
            Order.user_id == user_id,
            Order.service_type.in_(("standard", "white_internet")),
            or_(
                and_(
                    Order.status == OrderStatus.PAID,
                    Order.amount_rub > 0,
                ),
                and_(
                    Order.status.in_(
                        (
                            OrderStatus.PAID,
                            OrderStatus.REFUNDED,
                            OrderStatus.PARTIALLY_REFUNDED,
                        )
                    ),
                    discount_used_cond,
                ),
            ),
        )
    )
    if not isinstance(paid_orders, (int, float)):
        if paid_orders is not None:
            return False
        paid_orders = 0
    return int(paid_orders) == 0


async def mark_users_bot_blocked(session: AsyncSession, *user_ids: int) -> None:
    """Mark one or more internal User IDs as having blocked the bot."""
    clean_ids = [uid for uid in set(user_ids) if isinstance(uid, int) and 1 <= uid <= MAX_INT32]
    if not clean_ids:
        return
    await session.execute(
        update(User).where(User.id.in_(clean_ids)).values(is_bot_blocked=True)
    )


def get_effective_wi_active_condition(now=None):
    """Condition matching users with an active White Internet subscription."""
    if now is None:
        now = now_utc()
    xray_active_subq = select(WhiteInternetSubscription.user_id).where(
        WhiteInternetSubscription.status.in_([
            WhiteInternetStatus.ACTIVE,
            WhiteInternetStatus.PENDING,
            WhiteInternetStatus.EXHAUSTED,
        ]),
        WhiteInternetSubscription.expires_at > now,
        WhiteInternetSubscription.provisioning_status != WhiteInternetProvisioningStatus.PENDING_DELETE,
    )
    return User.id.in_(xray_active_subq)


def _std_active_subq(now=None):
    if now is None:
        now = now_utc()
    return select(VlessSubscription.user_id).where(VlessSubscription.expires_at > now)


def get_effective_active_condition(now=None):
    if now is None:
        now = now_utc()
    return or_(
        User.id.in_(_std_active_subq(now)),
        get_effective_wi_active_condition(now),
    )


def get_effective_expiring_3d_condition(now=None):
    if now is None:
        now = now_utc()
    limit_3d = now + timedelta(days=3)
    std_expiring = User.id.in_(
        select(VlessSubscription.user_id).where(
            VlessSubscription.expires_at > now,
            VlessSubscription.expires_at <= limit_3d,
        )
    )
    std_longer = User.id.in_(
        select(VlessSubscription.user_id).where(VlessSubscription.expires_at > limit_3d)
    )
    xray_expiring = User.id.in_(
        select(WhiteInternetSubscription.user_id).where(
            WhiteInternetSubscription.status.in_([
                WhiteInternetStatus.ACTIVE,
                WhiteInternetStatus.PENDING,
                WhiteInternetStatus.EXHAUSTED,
            ]),
            WhiteInternetSubscription.expires_at > now,
            WhiteInternetSubscription.expires_at <= limit_3d,
            WhiteInternetSubscription.provisioning_status != WhiteInternetProvisioningStatus.PENDING_DELETE,
        )
    )
    xray_longer = User.id.in_(
        select(WhiteInternetSubscription.user_id).where(
            WhiteInternetSubscription.status.in_([
                WhiteInternetStatus.ACTIVE,
                WhiteInternetStatus.PENDING,
                WhiteInternetStatus.EXHAUSTED,
            ]),
            WhiteInternetSubscription.expires_at > limit_3d,
            WhiteInternetSubscription.provisioning_status != WhiteInternetProvisioningStatus.PENDING_DELETE,
        )
    )
    return and_(
        or_(std_expiring, xray_expiring),
        ~std_longer,
        ~xray_longer,
    )


def get_effective_inactive_condition(now=None):
    if now is None:
        now = now_utc()
    xray_active_subq = select(WhiteInternetSubscription.user_id).where(
        WhiteInternetSubscription.status.in_([
            WhiteInternetStatus.ACTIVE,
            WhiteInternetStatus.PENDING,
            WhiteInternetStatus.EXHAUSTED,
        ]),
        WhiteInternetSubscription.expires_at > now,
        WhiteInternetSubscription.provisioning_status != WhiteInternetProvisioningStatus.PENDING_DELETE,
    )
    return and_(
        ~User.id.in_(_std_active_subq(now)),
        ~User.id.in_(xray_active_subq),
    )


def get_effective_expired_condition(now=None):
    if now is None:
        now = now_utc()
    inactive_cond = get_effective_inactive_condition(now)
    had_std = User.id.in_(
        select(VlessSubscription.user_id).where(VlessSubscription.expires_at.is_not(None))
    )
    had_xray = User.id.in_(select(WhiteInternetSubscription.user_id))
    return and_(or_(had_std, had_xray), inactive_cond)


def get_effective_never_condition():
    had_std = User.id.in_(
        select(VlessSubscription.user_id).where(VlessSubscription.expires_at.is_not(None))
    )
    return and_(
        ~had_std,
        ~User.id.in_(select(WhiteInternetSubscription.user_id)),
    )


async def get_user_filter_counts(session: AsyncSession) -> dict[str, int]:
    """Return aggregated counts for main user filter categories in a single query."""
    now = now_utc()
    stmt = select(
        func.count(User.id).label("total"),
        func.count(User.id).filter(
            User.created_at >= now - timedelta(days=7),
        ).label("new_7d"),
        func.count(User.id).filter(
            get_effective_active_condition(now),
        ).label("active"),
        func.count(User.id).filter(
            User.id.in_(_std_active_subq(now)),
        ).label("active_standard"),
        func.count(User.id).filter(
            get_effective_wi_active_condition(now),
        ).label("active_wi"),
        func.count(User.id).filter(
            get_effective_expiring_3d_condition(now),
        ).label("expiring_3d"),
        func.count(User.id).filter(
            get_effective_expired_condition(now),
        ).label("expired"),
        func.count(User.id).filter(
            get_effective_never_condition(),
        ).label("never"),
        func.count(User.id).filter(
            User.is_bot_blocked.is_(True)
        ).label("banned"),
    ).where(User.is_deleted.is_(False))
    result = (await session.execute(stmt)).one()
    return {
        "all": int(result.total or 0),
        "new_7d": int(result.new_7d or 0),
        "active": int(result.active or 0),
        "active_standard": int(result.active_standard or 0),
        "active_wi": int(result.active_wi or 0),
        "expiring_3d": int(result.expiring_3d or 0),
        "expired": int(result.expired or 0),
        "never": int(result.never or 0),
        "banned": int(result.banned or 0),
    }

